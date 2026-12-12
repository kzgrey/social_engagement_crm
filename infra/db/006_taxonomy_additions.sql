-- Phase 4 additive intent taxonomy expansion (no existing intent IDs removed)

INSERT INTO enrichment.intents (id, name, description, enabled)
VALUES
    (
        'endorsement_request.reader_book_review',
        'Reader book review',
        'Asks the recipient or readers to post a book review or rating on Amazon, Goodreads, or a retail platform.',
        TRUE
    )
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    enabled = EXCLUDED.enabled;
