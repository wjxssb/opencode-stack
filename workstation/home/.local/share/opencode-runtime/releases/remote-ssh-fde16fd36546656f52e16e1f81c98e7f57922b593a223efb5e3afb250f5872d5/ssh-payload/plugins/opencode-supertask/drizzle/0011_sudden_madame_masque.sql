CREATE TABLE `harness_canonical_operations` (
	`operation_ref` text PRIMARY KEY NOT NULL,
	`digest` text NOT NULL,
	`result_json` text NOT NULL,
	`recorded_at` integer DEFAULT 0 NOT NULL
);
--> statement-breakpoint
CREATE TABLE `harness_canonical_projections` (
	`task_id` integer PRIMARY KEY NOT NULL,
	`event_id` text NOT NULL,
	`sequence` integer NOT NULL,
	`state_ref` text NOT NULL,
	`projection_json` text NOT NULL
);
--> statement-breakpoint
CREATE TABLE `harness_cutovers` (
	`intent_ref` text PRIMARY KEY NOT NULL,
	`store_instance` text NOT NULL,
	`ledger_instance` text NOT NULL,
	`manifest_ref` text NOT NULL,
	`intent_json` text NOT NULL,
	`phase` text DEFAULT 'prepared' NOT NULL,
	`quiescence_ref` text,
	`binding_ack_ref` text,
	`canonical_ack_ref` text,
	`created_at` integer DEFAULT 0 NOT NULL,
	`updated_at` integer DEFAULT 0 NOT NULL
);
--> statement-breakpoint
CREATE TABLE `harness_task_bindings` (
	`task_id` integer PRIMARY KEY NOT NULL,
	`intent_ref` text NOT NULL,
	`canonical_task_id` text NOT NULL,
	`ledger_instance` text NOT NULL,
	`authority_epoch` integer NOT NULL,
	`legacy_state_ref` text NOT NULL
);
--> statement-breakpoint
CREATE TABLE `harness_writer_activations` (
	`protocol` integer PRIMARY KEY NOT NULL,
	`intent_ref` text NOT NULL,
	`activated_at` integer NOT NULL
);
