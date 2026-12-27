import type { EntityManager } from '@mikro-orm/core';
import { AiScoringProjectionService } from '@modules/ai-scoring/ai-scoring-projection.service';
import { ROUTING_APPLICATION_SUBMITTED } from '@modules/messaging/messaging.constants';
import { OutboxService } from '@modules/messaging/outbox.service';
import type { ApplicationScoringEvent } from '@modules/messaging/application-scoring-event';
import type { Application } from './application.schema';

/**
 * Queues the scoring request and its pending marker in the caller's
 * transaction. Submission, re-review and profile re-scoring all ask the AI
 * service for the same work, so the outbox envelope and projection reset stay
 * identical across all three paths.
 */
export async function enqueueApplicationScoring(
  em: EntityManager,
  outbox: OutboxService,
  aiScoring: AiScoringProjectionService,
  application: Application,
  payload: ApplicationScoringEvent,
): Promise<void> {
  outbox.enqueue(em, {
    aggregateType: 'application',
    aggregateId: application.id,
    eventType: 'application.submitted',
    routingKey: ROUTING_APPLICATION_SUBMITTED,
    payload: payload as unknown as Record<string, unknown>,
  });

  await aiScoring.markPending(em, {
    id: application.id,
    candidateId: application.candidateId,
    jobId: application.jobId,
  });
}
