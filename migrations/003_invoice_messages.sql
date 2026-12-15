ALTER TABLE merchants ADD COLUMN invoice_message_opt_in INTEGER NOT NULL DEFAULT 0;
CREATE TABLE invoice_messages (
    payment TEXT PRIMARY KEY REFERENCES payment_requests(id),
    status TEXT NOT NULL CHECK(status IN ('ready','sent','sending','review'))
);
