-- Opt-in only. No checkpoint can mutate the submitted payload or change task identity.
ALTER TABLE fabric_tasks ADD COLUMN IF NOT EXISTS handoff_checkpoint jsonb;
