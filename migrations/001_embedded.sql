CREATE TABLE IF NOT EXISTS links (
    id TEXT PRIMARY KEY, description TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents > 0),
    status TEXT NOT NULL DEFAULT 'open', transaction_id TEXT UNIQUE,
    created TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE merchants (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL, email_opt_in INTEGER NOT NULL DEFAULT 0,
    allow_ach INTEGER NOT NULL DEFAULT 0, created BIGINT NOT NULL
);
CREATE TABLE connections (
    merchant TEXT NOT NULL REFERENCES merchants(id), adapter TEXT NOT NULL,
    external_key TEXT NOT NULL, credentials TEXT, status TEXT NOT NULL,
    scout_after BIGINT NOT NULL DEFAULT 0, generation TEXT,
    PRIMARY KEY (merchant, adapter), UNIQUE(adapter, external_key),
    UNIQUE(merchant, adapter, external_key)
);
CREATE TABLE processors (
    merchant TEXT PRIMARY KEY REFERENCES merchants(id), form_id TEXT UNIQUE,
    provider_merchant TEXT UNIQUE, identity_id TEXT UNIQUE, profile_id TEXT,
    verified_name TEXT, status TEXT NOT NULL, refresh_after BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE pricing (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL REFERENCES merchants(id), strategy TEXT NOT NULL,
    card_bps INTEGER NOT NULL, card_fixed INTEGER NOT NULL, ach_bps INTEGER NOT NULL,
    ach_fixed INTEGER NOT NULL, costs TEXT NOT NULL, terms_url TEXT NOT NULL,
    created BIGINT NOT NULL, accepted BIGINT, effective BIGINT, fee_profile TEXT UNIQUE,
    UNIQUE(merchant,id)
);
CREATE INDEX merchant_pricing_history ON pricing(merchant,created);
CREATE TABLE payment_requests (
    id TEXT PRIMARY KEY, public_key TEXT NOT NULL UNIQUE, merchant TEXT NOT NULL REFERENCES merchants(id),
    adapter TEXT, external_key TEXT, invoice_id TEXT, customer_id TEXT,
    external_reference TEXT, description TEXT NOT NULL,
    cents BIGINT NOT NULL CHECK(cents > 0), currency TEXT NOT NULL CHECK(currency IN ('USD','CAD')),
    status TEXT NOT NULL, created BIGINT NOT NULL, expires BIGINT,
    UNIQUE(merchant, adapter, external_key, invoice_id),
    UNIQUE(merchant, external_reference), UNIQUE(merchant, id),
    FOREIGN KEY (merchant, adapter, external_key) REFERENCES connections(merchant, adapter, external_key)
);
CREATE TABLE checkout_sessions (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, payment TEXT NOT NULL,
    provider_link TEXT NOT NULL UNIQUE, token TEXT, pricing_id TEXT NOT NULL,
    method TEXT NOT NULL, status TEXT NOT NULL,
    cents BIGINT NOT NULL CHECK(cents > 0), currency TEXT NOT NULL,
    created BIGINT NOT NULL, expires BIGINT NOT NULL,
    UNIQUE(merchant,id),
    FOREIGN KEY (merchant, pricing_id) REFERENCES pricing(merchant,id),
    FOREIGN KEY (merchant, payment) REFERENCES payment_requests(merchant,id)
);
CREATE UNIQUE INDEX checkout_in_progress ON checkout_sessions(payment) WHERE status IN ('active','review');
CREATE TABLE transactions (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, payment TEXT NOT NULL,
    checkout TEXT UNIQUE, provider_id TEXT NOT NULL UNIQUE,
    method TEXT NOT NULL, cents BIGINT NOT NULL CHECK(cents > 0), currency TEXT NOT NULL,
    status TEXT NOT NULL, pricing_id TEXT, estimated_fee BIGINT,
    estimated_cost BIGINT, estimated_residual BIGINT, accounting_id TEXT, accounting_plan TEXT,
    created BIGINT NOT NULL, UNIQUE(merchant,id),
    FOREIGN KEY (merchant, checkout) REFERENCES checkout_sessions(merchant,id),
    FOREIGN KEY (merchant, pricing_id) REFERENCES pricing(merchant,id),
    FOREIGN KEY (merchant, payment) REFERENCES payment_requests(merchant,id)
);
CREATE TABLE refunds (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, tx TEXT NOT NULL,
    cents BIGINT NOT NULL CHECK(cents > 0), status TEXT NOT NULL, provider_id TEXT,
    requested BIGINT NOT NULL, UNIQUE(merchant,provider_id),
    FOREIGN KEY (merchant,tx) REFERENCES transactions(merchant,id)
);
CREATE TABLE events (
    source TEXT NOT NULL, account TEXT NOT NULL, event_id TEXT NOT NULL, created BIGINT NOT NULL,
    PRIMARY KEY(source,account,event_id)
);
CREATE TABLE jobs (
    job_key TEXT PRIMARY KEY, merchant TEXT NOT NULL REFERENCES merchants(id), kind TEXT NOT NULL,
    subject TEXT NOT NULL, due BIGINT NOT NULL, data TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ready', error TEXT
);
CREATE INDEX jobs_ready ON jobs(status,due);
CREATE INDEX payment_requests_merchant ON payment_requests(merchant,status);
CREATE TABLE api_keys (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL REFERENCES merchants(id), digest TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL, created BIGINT NOT NULL, revoked BIGINT
);
CREATE TABLE api_operations (
    merchant TEXT NOT NULL REFERENCES merchants(id), operation TEXT NOT NULL, idem_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(merchant,operation,idem_key)
);
CREATE TABLE rate_limits (
    bucket TEXT NOT NULL, window_start BIGINT NOT NULL, hits INTEGER NOT NULL,
    PRIMARY KEY(bucket,window_start)
);
CREATE TABLE email_deliveries (
    payment TEXT PRIMARY KEY REFERENCES payment_requests(id), status TEXT NOT NULL
);
CREATE TABLE webhook_destinations (
    merchant TEXT PRIMARY KEY REFERENCES merchants(id), url TEXT NOT NULL, secret TEXT NOT NULL
);
CREATE TABLE billing_statements (
    statement_id TEXT NOT NULL, month TEXT NOT NULL, currency TEXT NOT NULL CHECK(currency IN ('USD','CAD')),
    confirmed_minor BIGINT NOT NULL, fees_minor BIGINT, costs_minor BIGINT, created BIGINT NOT NULL,
    PRIMARY KEY(statement_id,currency)
);
CREATE TABLE audit_events (
    merchant TEXT REFERENCES merchants(id), action TEXT NOT NULL, subject TEXT NOT NULL,
    created BIGINT NOT NULL
);

CREATE TABLE transaction_fees (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, tx TEXT NOT NULL, amount BIGINT NOT NULL,
    currency TEXT NOT NULL, category TEXT, kind TEXT, provider_profile TEXT,
    FOREIGN KEY (merchant,tx) REFERENCES transactions(merchant,id)
);
CREATE TABLE deployment_environment (singleton INTEGER PRIMARY KEY CHECK(singleton=1), mode TEXT NOT NULL);
