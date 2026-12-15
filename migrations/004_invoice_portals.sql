CREATE TABLE invoice_portals (
    merchant TEXT PRIMARY KEY REFERENCES merchants(id),
    public_key TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1
);
