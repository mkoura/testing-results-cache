-- NULL keeps existing uploads at <id>.zip. New uploads name the ZIP revision
-- in the same transaction that publishes its timestamp and facts.
ALTER TABLE sync_results ADD COLUMN zip_revision TEXT;
