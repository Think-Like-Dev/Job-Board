import { Migration } from '@mikro-orm/migrations';

/**
 * Drops the AI scoring weights version from the projection.
 *
 * Scores are no longer keyed by a weights version: existing projection rows
 * are purged with the old scoring run when the model changes, and new results
 * carry no version.
 */
export class Migration20261220000000 extends Migration {
  override up(): void {
    this.addSql(
      `ALTER TABLE "application_ai_scores" DROP COLUMN IF EXISTS "weights_version";`,
    );
  }

  override down(): void {
    this.addSql(
      `ALTER TABLE "application_ai_scores" ADD COLUMN IF NOT EXISTS "weights_version" text NULL;`,
    );
  }
}
