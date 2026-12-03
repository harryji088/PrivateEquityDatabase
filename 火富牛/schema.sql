PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS managers (
    registration_no TEXT PRIMARY KEY,
    tracking_name TEXT NOT NULL,
    tracking_status TEXT NOT NULL DEFAULT '跟踪中',
    research_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS products (
    filing_no TEXT NOT NULL PRIMARY KEY CHECK (length(trim(filing_no)) > 0),
    registration_no TEXT NOT NULL REFERENCES managers(registration_no),
    full_name TEXT NOT NULL,
    established_on TEXT,
    primary_strategy TEXT,
    secondary_strategy TEXT
);

CREATE INDEX IF NOT EXISTS products_by_manager ON products(registration_no);

CREATE TABLE IF NOT EXISTS product_watchlist (
    filing_no TEXT NOT NULL PRIMARY KEY REFERENCES products(filing_no),
    added_at TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS watched_products_by_manager AS
SELECT p.registration_no, m.tracking_name, p.filing_no, p.full_name,
       p.established_on, p.primary_strategy, p.secondary_strategy, w.added_at
FROM product_watchlist AS w
JOIN products AS p ON p.filing_no = w.filing_no
JOIN managers AS m ON m.registration_no = p.registration_no;

CREATE TABLE IF NOT EXISTS product_nav_queries (
    id INTEGER PRIMARY KEY,
    filing_no TEXT NOT NULL REFERENCES products(filing_no),
    nav_source TEXT NOT NULL CHECK (nav_source IN ('平台', '团队')),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('returned', 'no_data', 'restricted', 'error')),
    result_rows INTEGER NOT NULL,
    message TEXT,
    UNIQUE (filing_no, nav_source, start_date, end_date, fetched_at)
);

CREATE TABLE IF NOT EXISTS product_nav_history (
    filing_no TEXT NOT NULL REFERENCES products(filing_no),
    nav_source TEXT NOT NULL CHECK (nav_source IN ('平台', '团队')),
    nav_date TEXT NOT NULL,
    unit_nav TEXT,
    cumulative_nav TEXT,
    adjusted_nav TEXT,
    query_id INTEGER NOT NULL REFERENCES product_nav_queries(id),
    CHECK (unit_nav IS NOT NULL OR cumulative_nav IS NOT NULL OR adjusted_nav IS NOT NULL),
    PRIMARY KEY (filing_no, nav_source, nav_date)
);

CREATE TABLE IF NOT EXISTS product_nav_conflicts (
    query_id INTEGER NOT NULL REFERENCES product_nav_queries(id),
    nav_date TEXT NOT NULL,
    incoming_values TEXT NOT NULL,
    PRIMARY KEY (query_id, nav_date, incoming_values)
);

CREATE VIEW IF NOT EXISTS watched_product_nav_coverage AS
SELECT w.filing_no, q.nav_source, q.status, q.start_date, q.end_date, q.fetched_at, q.message,
       count(h.nav_date) AS nav_points, count(h.unit_nav) AS unit_nav_points,
       count(h.cumulative_nav) AS cumulative_nav_points,
       min(h.nav_date) AS first_nav_date, max(h.nav_date) AS last_nav_date
FROM product_watchlist AS w
JOIN product_nav_queries AS q ON q.filing_no = w.filing_no
LEFT JOIN product_nav_history AS h ON h.filing_no = q.filing_no AND h.nav_source = q.nav_source
WHERE q.id = (
    SELECT id FROM product_nav_queries
    WHERE filing_no = q.filing_no AND nav_source = q.nav_source
    ORDER BY fetched_at DESC, id DESC LIMIT 1
)
GROUP BY q.id;

CREATE TABLE IF NOT EXISTS manager_product_batches (
    id INTEGER PRIMARY KEY,
    registration_no TEXT NOT NULL REFERENCES managers(registration_no),
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    reported_count INTEGER NOT NULL,
    UNIQUE (registration_no, source, fetched_at)
);

CREATE TABLE IF NOT EXISTS manager_product_list_rows (
    batch_id INTEGER NOT NULL REFERENCES manager_product_batches(id),
    position INTEGER NOT NULL,
    filing_no TEXT REFERENCES products(filing_no),
    reported_filing_no TEXT,
    full_name TEXT NOT NULL,
    primary_strategy TEXT,
    secondary_strategy TEXT,
    established_on TEXT,
    last_nav_date TEXT,
    last_nav TEXT,
    review_reason TEXT,
    source_json TEXT NOT NULL,
    PRIMARY KEY (batch_id, position)
);

CREATE VIEW IF NOT EXISTS active_products_by_manager AS
SELECT b.registration_no, m.tracking_name, r.filing_no, r.reported_filing_no, r.full_name,
       r.primary_strategy, r.secondary_strategy, r.established_on,
       r.last_nav_date, r.last_nav, r.review_reason, b.source, b.fetched_at
FROM manager_product_batches AS b
JOIN managers AS m ON m.registration_no = b.registration_no
JOIN manager_product_list_rows AS r ON r.batch_id = b.id
WHERE b.id = (
    SELECT id FROM manager_product_batches
    WHERE registration_no = b.registration_no AND source = b.source
    ORDER BY fetched_at DESC, id DESC LIMIT 1
);

CREATE TABLE IF NOT EXISTS manager_snapshots (
    id INTEGER PRIMARY KEY,
    registration_no TEXT NOT NULL REFERENCES managers(registration_no),
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    full_name TEXT NOT NULL,
    founded_on TEXT,
    profile_json TEXT NOT NULL,
    scale_json TEXT NOT NULL,
    strategy_indices_json TEXT NOT NULL,
    UNIQUE (registration_no, source, fetched_at)
);

CREATE TABLE IF NOT EXISTS manager_scale_history (
    snapshot_id INTEGER NOT NULL REFERENCES manager_snapshots(id),
    report_month TEXT NOT NULL,
    scale_band TEXT,
    active_funds INTEGER,
    PRIMARY KEY (snapshot_id, report_month)
);

CREATE TABLE IF NOT EXISTS manager_due_diligence_checks (
    id INTEGER PRIMARY KEY,
    registration_no TEXT NOT NULL REFERENCES managers(registration_no),
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('returned', 'not_found')),
    response_json TEXT NOT NULL,
    UNIQUE (registration_no, source, endpoint, fetched_at)
);

CREATE TABLE IF NOT EXISTS manager_due_diligence_records (
    check_id INTEGER NOT NULL REFERENCES manager_due_diligence_checks(id),
    position INTEGER NOT NULL,
    label TEXT,
    details_json TEXT NOT NULL,
    PRIMARY KEY (check_id, position)
);

CREATE VIEW IF NOT EXISTS manager_due_diligence_overview AS
SELECT c.registration_no, m.tracking_name, c.endpoint, c.source, c.fetched_at,
       c.status, count(r.position) AS record_count
FROM manager_due_diligence_checks AS c
JOIN managers AS m ON m.registration_no = c.registration_no
LEFT JOIN manager_due_diligence_records AS r ON r.check_id = c.id
WHERE c.id = (
    SELECT id FROM manager_due_diligence_checks
    WHERE registration_no = c.registration_no AND source = c.source AND endpoint = c.endpoint
    ORDER BY fetched_at DESC, id DESC LIMIT 1
)
GROUP BY c.id;

CREATE VIEW IF NOT EXISTS manager_overview AS
SELECT m.registration_no, m.tracking_name, m.tracking_status,
       s.full_name, s.source, s.fetched_at,
       h.report_month, h.scale_band, h.active_funds
FROM managers AS m
LEFT JOIN manager_snapshots AS s ON s.id = (
    SELECT id FROM manager_snapshots
    WHERE registration_no = m.registration_no AND source = '火富牛'
    ORDER BY fetched_at DESC, id DESC LIMIT 1
)
LEFT JOIN manager_scale_history AS h ON h.snapshot_id = s.id
    AND h.report_month = (
        SELECT max(report_month) FROM manager_scale_history WHERE snapshot_id = s.id
    );
