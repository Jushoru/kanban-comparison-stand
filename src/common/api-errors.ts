import { applyDecorators } from '@nestjs/common';
import { ApiResponse } from '@nestjs/swagger';
import { ErrorDto } from './dto';

const descriptions: Record<number, string> = {
  400: 'Invalid body, route parameter, query or position',
  404: 'The requested or referenced entity does not exist',
  409: 'Conflicting change; reload the board before retrying. Cross-board moves are not supported.',
  500: 'Unexpected server or database error; internal details are not exposed',
  503: 'Database is unavailable',
};

const exampleMessages: Record<number, string | string[]> = {
  400: ['title must be a string'],
  404: 'Board not found',
  409: 'Conflicting change; reload the board and retry',
  500: 'Internal server error',
  503: 'Database is unavailable',
};

export function ApiErrors(...statuses: number[]) {
  return applyDecorators(...statuses.map((status) => ApiResponse({
    status,
    type: ErrorDto,
    description: descriptions[status],
    example: {
      statusCode: status,
      message: exampleMessages[status] ?? 'Request failed',
      timestamp: '2026-01-01T00:00:00.000Z',
    },
  })));
}
