CREATE TABLE companies (
    company text PRIMARY KEY
);

INSERT INTO companies (company) VALUES ('alder'), ('birch');

CREATE TABLE revisions (
    company text NOT NULL REFERENCES companies (company),
    document_id text NOT NULL,
    revision numeric NOT NULL CHECK (revision > 0 AND scale(revision) = 0),
    business jsonb NOT NULL,
    supplier_key text,
    PRIMARY KEY (company, document_id, revision)
);

CREATE TABLE documents (
    company text NOT NULL,
    document_id text NOT NULL,
    revision numeric NOT NULL,
    PRIMARY KEY (company, document_id),
    FOREIGN KEY (company, document_id, revision)
        REFERENCES revisions (company, document_id, revision)
);

CREATE TABLE accepted_events (
    company text NOT NULL,
    event_id text NOT NULL,
    document_id text NOT NULL,
    revision numeric NOT NULL,
    PRIMARY KEY (company, event_id),
    FOREIGN KEY (company, document_id, revision)
        REFERENCES revisions (company, document_id, revision)
);
