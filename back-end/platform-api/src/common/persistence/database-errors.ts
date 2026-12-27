import { UniqueConstraintViolationException } from '@mikro-orm/core';

/**
 * True when a write lost a race on a unique database constraint.
 *
 * MikroORM usually wraps PostgreSQL `23505` in
 * `UniqueConstraintViolationException`, but raw driver errors can still
 * surface the code directly.
 */
export function isUniqueViolation(error: unknown): boolean {
  if (error instanceof UniqueConstraintViolationException) return true;
  return (error as { code?: string } | null)?.code === '23505';
}
