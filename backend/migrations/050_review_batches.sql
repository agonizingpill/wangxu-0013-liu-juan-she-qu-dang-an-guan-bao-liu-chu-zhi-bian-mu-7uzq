-- Year-end review roster: 120 box summaries compete for 20 review seats.
-- The batch and its candidates are durable so generation can resume after an
-- interruption; seat rows carry hard uniqueness guarantees against double
-- occupation.  These tables only reference archive_boxes; the review flow
-- never writes to disposition_* tables, so signed handoffs are untouched.

CREATE TABLE review_batches (
    batch_no text PRIMARY KEY CHECK (batch_no ~ '^[A-Z0-9-]{3,40}$'),
    year integer NOT NULL CHECK (year BETWEEN 2000 AND 2100),
    seat_limit integer NOT NULL CHECK (seat_limit BETWEEN 1 AND 100),
    max_per_series integer CHECK (max_per_series IS NULL OR max_per_series BETWEEN 1 AND 100),
    series_scope jsonb NOT NULL DEFAULT '{"series": []}'::jsonb
        CHECK (jsonb_typeof(series_scope) = 'object'),
    params_digest text NOT NULL CHECK (length(params_digest) = 64),
    status text NOT NULL DEFAULT 'created'
        CHECK (status IN ('created', 'scoring', 'allocating', 'claiming', 'interrupted', 'completed', 'failed')),
    stage text NOT NULL DEFAULT 'init' CHECK (length(stage) BETWEEN 1 AND 40),
    total_count integer NOT NULL DEFAULT 0 CHECK (total_count >= 0),
    processed_count integer NOT NULL DEFAULT 0 CHECK (processed_count >= 0),
    seat_count integer NOT NULL DEFAULT 0 CHECK (seat_count >= 0),
    elapsed_ms integer CHECK (elapsed_ms IS NULL OR elapsed_ms >= 0),
    checklist jsonb CHECK (checklist IS NULL OR jsonb_typeof(checklist) = 'object'),
    created_by text NOT NULL CHECK (length(created_by) BETWEEN 1 AND 80),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE INDEX review_batches_recent ON review_batches (created_at DESC, batch_no DESC);

-- One durable scoring row per source box per batch.  Populated in committed
-- chunks; processed_count on the batch is the resume cursor into the stable
-- accession-ordered source scan.
CREATE TABLE review_candidates (
    batch_no text NOT NULL REFERENCES review_batches(batch_no) ON DELETE CASCADE,
    accession text NOT NULL REFERENCES archive_boxes(accession),
    series_code text NOT NULL REFERENCES record_series(code),
    assessment_id bigint,
    category text CHECK (category IS NULL OR category IN ('short', 'extended', 'permanent')),
    confidence double precision CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    matched_terms integer CHECK (matched_terms IS NULL OR matched_terms >= 0),
    risk_score double precision NOT NULL CHECK (risk_score BETWEEN 0 AND 1),
    risk_signals jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(risk_signals) = 'array'),
    risk_lines jsonb NOT NULL CHECK (jsonb_typeof(risk_lines) = 'array'),
    clean_summary text NOT NULL,
    raw_digest text NOT NULL CHECK (length(raw_digest) = 64),
    duplicate_removed integer NOT NULL DEFAULT 0 CHECK (duplicate_removed >= 0),
    doubled_collapsed boolean NOT NULL DEFAULT false,
    single_line boolean NOT NULL DEFAULT false,
    signed boolean NOT NULL DEFAULT false,
    manifest_no text,
    hold_nos jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(hold_nos) = 'array'),
    scored_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_no, accession)
);

CREATE INDEX review_candidates_rank
    ON review_candidates (batch_no, risk_score DESC, accession);
CREATE INDEX review_candidates_series
    ON review_candidates (batch_no, series_code);
CREATE INDEX review_candidates_category
    ON review_candidates (batch_no, category);

-- Seats: the primary key is the seat slot within a batch and the unique
-- (batch_no, accession) constraint makes duplicate occupation impossible,
-- even when a resumed or concurrent runner replays the claim plan.
CREATE TABLE review_batch_items (
    batch_no text NOT NULL REFERENCES review_batches(batch_no) ON DELETE CASCADE,
    seat_no integer NOT NULL CHECK (seat_no >= 1),
    accession text NOT NULL REFERENCES archive_boxes(accession),
    series_code text NOT NULL REFERENCES record_series(code),
    category text CHECK (category IS NULL OR category IN ('short', 'extended', 'permanent')),
    risk_score double precision NOT NULL CHECK (risk_score BETWEEN 0 AND 1),
    risk_rank integer NOT NULL CHECK (risk_rank >= 1),
    reason text NOT NULL CHECK (reason IN (
        'permanent_protected',
        'risk_ranked',
        'risk_ranked_cap_relaxed'
    )),
    risk_lines jsonb NOT NULL CHECK (jsonb_typeof(risk_lines) = 'array'),
    clean_summary text NOT NULL,
    duplicate_removed integer NOT NULL DEFAULT 0 CHECK (duplicate_removed >= 0),
    doubled_collapsed boolean NOT NULL DEFAULT false,
    single_line boolean NOT NULL DEFAULT false,
    risk_signals jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(risk_signals) = 'array'),
    hold_nos jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(hold_nos) = 'array'),
    signed boolean NOT NULL DEFAULT false,
    manifest_no text,
    claim_token text NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_no, seat_no),
    UNIQUE (batch_no, accession)
);

CREATE INDEX review_batch_items_accession ON review_batch_items (accession);
CREATE INDEX review_batch_items_series ON review_batch_items (batch_no, series_code);
