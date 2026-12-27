import { BadRequestException } from '@nestjs/common';
import type { EntityManager } from '@mikro-orm/core';
import {
  markDeleted,
  type SoftDeletable,
} from '@common/persistence/soft-delete';
import { indexById } from '@common/utils/query';

type SyncableRow = { id: string; updatedAt?: Date } & SoftDeletable;

interface SyncCollectionOptions<
  Row extends SyncableRow,
  Item extends { id?: string },
> {
  em: EntityManager;
  existing: Row[];
  items: Item[];
  notFoundMessage: string;
  validate: (item: Item) => void;
  update: (row: Row, item: Item) => void;
  create: (item: Item) => Row;
}

/** Replaces a candidate-owned collection, soft-deleting rows omitted from the payload. */
export function syncProfileCollection<
  Row extends SyncableRow,
  Item extends { id?: string },
>(options: SyncCollectionOptions<Row, Item>): void {
  const { em, existing, items, notFoundMessage, validate, update, create } =
    options;
  const byId = indexById(existing);
  const keep = new Set<string>();

  for (const item of items) {
    validate(item);
    if (item.id) {
      const row = byId.get(item.id);
      if (!row) {
        throw new BadRequestException(notFoundMessage);
      }
      update(row, item);
      row.updatedAt = new Date();
      keep.add(row.id);
      continue;
    }
    const row = create(item);
    em.persist(row);
    keep.add(row.id);
  }

  for (const row of existing) {
    if (!keep.has(row.id)) markDeleted(row);
  }
}
