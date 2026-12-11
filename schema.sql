CREATE TABLE IF NOT EXISTS batches (
    id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    repeated_rows integer NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    batch text REFERENCES batches(id), ref text, customer text NOT NULL,
    due bigint NOT NULL CHECK(due>0), PRIMARY KEY (batch, ref)
);
CREATE TABLE IF NOT EXISTS payments (
    batch text REFERENCES batches(id), tx text, ref text, payer text NOT NULL,
    amount bigint NOT NULL CHECK(amount>0), PRIMARY KEY (batch, tx)
);
CREATE INDEX IF NOT EXISTS payment_refs ON payments(batch,ref);
CREATE TABLE IF NOT EXISTS decisions (
    batch text REFERENCES batches(id), case_id text, ref text,
    customer text, payer text, due bigint, paid bigint NOT NULL,
    operations text[] NOT NULL, reason text NOT NULL,
    PRIMARY KEY (batch, case_id)
);
CREATE TABLE IF NOT EXISTS notices (
    batch text PRIMARY KEY REFERENCES batches(id), branch text NOT NULL,
    manual integer NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
