import type {
  IPaginatedMeta,
  IPaginatedResult,
} from '@common/interfaces/paginated-result.interface';

/** Controller-facing pagination summary shared by list endpoints. */
export interface IPaginationResponse {
  page: number;
  limit: number;
  total: number;
  totalPages: number;
}

/** Builds the shared `{ data, meta }` page envelope for list endpoints.
 *
 * Keeping the metadata calculation here ensures every module reports the same
 * item count, page count and current page for identical query inputs.
 */
export function buildPaginatedResult<T>(
  data: T[],
  totalItems: number,
  currentPage: number,
  itemsPerPage: number,
): IPaginatedResult<T> {
  return {
    data,
    meta: {
      totalItems,
      itemCount: data.length,
      itemsPerPage,
      totalPages: Math.ceil(totalItems / itemsPerPage),
      currentPage,
    },
  };
}

/** Maps page items while preserving the existing pagination metadata. */
export function mapPaginatedResult<Input, Output>(
  page: IPaginatedResult<Input>,
  mapper: (item: Input) => Output,
): IPaginatedResult<Output> {
  return {
    data: page.data.map(mapper),
    meta: page.meta,
  };
}

/** Builds the public pagination block from the query and database metadata. */
export function toPaginationResponse(
  query: { page: number; limit: number },
  meta: Pick<IPaginatedMeta, 'totalItems' | 'totalPages'>,
): IPaginationResponse {
  return {
    page: query.page,
    limit: query.limit,
    total: meta.totalItems,
    totalPages: meta.totalPages,
  };
}
