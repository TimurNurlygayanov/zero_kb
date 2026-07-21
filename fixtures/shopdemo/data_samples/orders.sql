-- reference dump from the test environment (untrusted, context only)
CREATE TABLE orders (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    total NUMERIC(10, 2) NOT NULL,
    status TEXT NOT NULL DEFAULT 'new'
);

INSERT INTO orders (id, customer_id, total, status) VALUES (1, 101, 49.90, 'new');
INSERT INTO orders (id, customer_id, total, status) VALUES (2, 101, 15.00, 'paid');
INSERT INTO orders (id, customer_id, total, status) VALUES (3, 102, 99.99, 'shipped');
