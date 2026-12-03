ALTER TABLE checkout_sessions ADD COLUMN pricing_verified INTEGER NOT NULL DEFAULT 1 CHECK(pricing_verified IN (0,1));
