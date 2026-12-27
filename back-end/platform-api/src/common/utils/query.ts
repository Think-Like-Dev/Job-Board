import type { EntitySchema, FilterQuery } from '@mikro-orm/core';
import type { EntityManager } from '@mikro-orm/postgresql';

/** Indexes rows by their primary key for O(1) lookups after batch reads. */
export function indexById<Entity extends { id: string }>(
  rows: Entity[],
): Map<string, Entity> {
  return new Map(rows.map((row) => [row.id, row]));
}

/**
 * Loads a batch of entities by id in one query, ignoring empty/duplicate ids.
 * Returns an id-keyed map; missing rows are simply absent.
 */
export async function findByIds<Entity extends { id: string }>(
  em: EntityManager,
  schema: EntitySchema<Entity>,
  ids: string[],
): Promise<Map<string, Entity>> {
  const uniqueIds = [...new Set(ids.filter(Boolean))];
  if (!uniqueIds.length) {
    return new Map();
  }

  // MikroORM cannot infer a narrowed id filter through the generic EntitySchema.
  const where = { id: { $in: uniqueIds } } as unknown as FilterQuery<Entity>;
  const rows = await em.find(schema, where);
  return indexById(rows);
}
