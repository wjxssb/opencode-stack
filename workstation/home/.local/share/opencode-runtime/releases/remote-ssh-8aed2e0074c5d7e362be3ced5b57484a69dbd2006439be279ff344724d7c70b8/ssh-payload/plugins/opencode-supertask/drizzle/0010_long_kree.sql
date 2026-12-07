CREATE TABLE `harness_store` (
	`id` integer PRIMARY KEY NOT NULL,
	`store_instance` text NOT NULL,
	`minimum_writer` integer DEFAULT 0 NOT NULL,
	`activation_ref` text,
	`activated_at` integer,
	`created_at` integer DEFAULT 0 NOT NULL
);
