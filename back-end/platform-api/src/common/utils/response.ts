import type { IPaginatedMeta } from '@common/interfaces/paginated-result.interface';
import { toPaginationResponse, type IPaginationResponse } from './pagination';

/** Standard successful API response envelope. */
export interface ISuccessResponse<T> {
  success: true;
  message: string;
  data: T;
}

/** Standard successful paginated response envelope. */
export interface IPaginatedResponse<T> extends ISuccessResponse<T> {
  pagination: IPaginationResponse;
}

export function successResponse<T>(
  message: string,
  data: T,
): ISuccessResponse<T> {
  return { success: true, message, data };
}

export function paginatedResponse<T>(
  message: string,
  data: T,
  query: { page: number; limit: number },
  meta: Pick<IPaginatedMeta, 'totalItems' | 'totalPages'>,
): IPaginatedResponse<T> {
  return {
    success: true,
    message,
    data,
    pagination: toPaginationResponse(query, meta),
  };
}
