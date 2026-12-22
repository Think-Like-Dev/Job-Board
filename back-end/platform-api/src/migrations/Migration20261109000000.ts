import { Migration } from '@mikro-orm/migrations';

/**
 * Recruiter provenance and the denormalized experience total used by the
 * candidates list.
 *
 * - `created_by` mirrors `jobs.created_by` (nullable, RESTRICT) so a
 *   recruiter-created candidate keeps an auditable owner.
 * - `total_experience_months` is the denormalized total used by the
 *   candidates list.
 *
 * The downgrade removes both columns and their index/FK, restoring the
 * pre-module structure. The derived data is intentionally discarded because
 * the old structure has nowhere to keep it.
 */
export class Migration20261109000000 extends Migration {
  override up(): void {
    this.addSql(`ALTER TABLE "candidates" ADD COLUMN "created_by" uuid NULL;`);
    this.addSql(
      `ALTER TABLE "candidates" ADD COLUMN "total_experience_months" integer NOT NULL DEFAULT 0;`,
    );
    this.addSql(
      `CREATE INDEX "candidates_created_by_index" ON "candidates" ("created_by");`,
    );
    this.addSql(
      `ALTER TABLE "candidates" ADD CONSTRAINT "fk_users_id_candidates_created_by" FOREIGN KEY ("created_by") REFERENCES "users" ("id") ON UPDATE NO ACTION ON DELETE RESTRICT DEFERRABLE INITIALLY IMMEDIATE;`,
    );
  }

  override down(): void {
    this.addSql(
      `ALTER TABLE "candidates" DROP CONSTRAINT IF EXISTS "fk_users_id_candidates_created_by";`,
    );
    this.addSql(`DROP INDEX IF EXISTS "candidates_created_by_index";`);
    this.addSql(
      `ALTER TABLE "candidates" DROP COLUMN IF EXISTS "total_experience_months";`,
    );
    this.addSql(`ALTER TABLE "candidates" DROP COLUMN IF EXISTS "created_by";`);
  }
}
