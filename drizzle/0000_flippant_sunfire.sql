CREATE TABLE `sourcing_cases` (
	`id` text PRIMARY KEY NOT NULL,
	`query` text NOT NULL,
	`impa_code` text DEFAULT '' NOT NULL,
	`specification` text DEFAULT '' NOT NULL,
	`quantity` real DEFAULT 0 NOT NULL,
	`unit` text DEFAULT 'EA' NOT NULL,
	`due_date` text DEFAULT '' NOT NULL,
	`category` text DEFAULT 'Unclassified' NOT NULL,
	`expand_search` integer DEFAULT false NOT NULL,
	`status` text DEFAULT 'Open' NOT NULL,
	`created_at` text NOT NULL
);
--> statement-breakpoint
CREATE INDEX `idx_sourcing_cases_category_created` ON `sourcing_cases` (`category`,`created_at`);--> statement-breakpoint
CREATE INDEX `idx_sourcing_cases_impa_code` ON `sourcing_cases` (`impa_code`);--> statement-breakpoint
CREATE TABLE `vendor_notes` (
	`vendor_id` text PRIMARY KEY NOT NULL,
	`note` text DEFAULT '' NOT NULL,
	`updated_at` text NOT NULL
);
--> statement-breakpoint
CREATE TABLE `vendor_outcomes` (
	`id` text PRIMARY KEY NOT NULL,
	`case_id` text,
	`vendor_id` text NOT NULL,
	`product_description` text NOT NULL,
	`impa_code` text DEFAULT '' NOT NULL,
	`category` text DEFAULT 'Unclassified' NOT NULL,
	`result` text NOT NULL,
	`actual_price` real,
	`currency` text DEFAULT 'USD' NOT NULL,
	`quantity` real,
	`unit` text DEFAULT 'EA' NOT NULL,
	`pack_size` real,
	`pack_unit` text DEFAULT 'EA/CS' NOT NULL,
	`lead_days` integer,
	`notes` text DEFAULT '' NOT NULL,
	`created_at` text NOT NULL
);
--> statement-breakpoint
CREATE INDEX `idx_vendor_outcomes_vendor_category` ON `vendor_outcomes` (`vendor_id`,`category`);--> statement-breakpoint
CREATE INDEX `idx_vendor_outcomes_case_id` ON `vendor_outcomes` (`case_id`);--> statement-breakpoint
CREATE INDEX `idx_vendor_outcomes_impa_code` ON `vendor_outcomes` (`impa_code`);
