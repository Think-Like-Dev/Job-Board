import {
  Injectable,
  Logger,
  OnApplicationBootstrap,
  OnApplicationShutdown,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { LockMode, QueryOrder, raw } from '@mikro-orm/core';
import { EntityManager as PostgreSqlEntityManager } from '@mikro-orm/postgresql';
import type { AppConfig } from '@src/config/configuration';
import { OutboxStatus } from '@common/constants/enums';
import { OutboxEventSchema, type OutboxEvent } from './outbox.schema';
import { RabbitMqPublisher } from './rabbitmq.publisher';

/** Longest a failed event waits before the next attempt. */
const MAX_BACKOFF_SECONDS = 300;

/**
 * Publishes the outbox records that are waiting to go out.
 *
 * The relay claims rows with `FOR UPDATE SKIP LOCKED`, so two API instances
 * never publish the same record. The publish happens inside the transaction
 * that holds the row lock: if the process dies mid-publish the transaction
 * rolls back and the record is simply retried later. The AI side is
 * idempotent, so a duplicate delivery is harmless.
 */
@Injectable()
export class OutboxRelayService
  implements OnApplicationBootstrap, OnApplicationShutdown
{
  private readonly logger = new Logger(OutboxRelayService.name);

  private timer?: NodeJS.Timeout;
  private running = false;

  constructor(
    private readonly em: PostgreSqlEntityManager,
    private readonly publisher: RabbitMqPublisher,
    private readonly config: ConfigService<AppConfig, true>,
  ) {}

  onApplicationBootstrap(): void {
    const { outboxPollMs } = this.config.get('rabbitmq', { infer: true });
    this.timer = setInterval(() => {
      void this.publishPending();
    }, outboxPollMs);
    this.timer.unref?.();
    this.logger.log(`Outbox relay started (every ${outboxPollMs}ms)`);
  }

  onApplicationShutdown(): void {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = undefined;
    }
  }

  /** Publishes one batch. Returns how many records reached the broker. */
  async publishPending(): Promise<number> {
    if (this.running) {
      return 0;
    }
    this.running = true;

    try {
      const { outboxBatchSize, maxPublishAttempts } = this.config.get(
        'rabbitmq',
        { infer: true },
      );

      return await this.em.transactional(async (txEm) => {
        const claimed = await this.claim(txEm, outboxBatchSize);
        let published = 0;

        for (const event of claimed) {
          try {
            await this.publisher.publish(event.routingKey, event.payload);
            await txEm
              .createQueryBuilder(OutboxEventSchema)
              .update({
                status: OutboxStatus.PUBLISHED,
                publishedAt: raw('now()'),
                lastError: null,
              })
              .where({ id: event.id })
              .execute();
            published += 1;
          } catch (error) {
            await this.defer(txEm, event, error, maxPublishAttempts);
          }
        }

        return published;
      });
    } catch (error) {
      this.logger.error(
        `Outbox relay failed: ${error instanceof Error ? error.message : String(error)}`,
      );
      return 0;
    } finally {
      this.running = false;
    }
  }

  private async claim(
    em: PostgreSqlEntityManager,
    limit: number,
  ): Promise<OutboxEvent[]> {
    return em.find(
      OutboxEventSchema,
      {
        status: OutboxStatus.PENDING,
        nextAttemptAt: { $lte: raw('now()') },
      },
      {
        orderBy: { createdAt: QueryOrder.ASC },
        limit,
        lockMode: LockMode.PESSIMISTIC_PARTIAL_WRITE,
      },
    );
  }

  private async defer(
    em: PostgreSqlEntityManager,
    event: OutboxEvent,
    error: unknown,
    maxAttempts: number,
  ): Promise<void> {
    const message = error instanceof Error ? error.message : String(error);
    const attempts = event.attempts + 1;
    const dead = attempts >= maxAttempts;
    const delaySeconds = Math.min(2 ** attempts, MAX_BACKOFF_SECONDS);

    await em
      .createQueryBuilder(OutboxEventSchema)
      .update({
        attempts,
        status: dead ? OutboxStatus.FAILED : OutboxStatus.PENDING,
        lastError: message.slice(0, 2_000),
        nextAttemptAt: raw("now() + (? * interval '1 second')", [delaySeconds]),
      })
      .where({ id: event.id })
      .execute();

    if (dead) {
      this.logger.error(
        `Outbox event ${event.id} (${event.routingKey}) failed permanently after ${attempts} attempts: ${message}`,
      );
    } else {
      this.logger.warn(
        `Outbox event ${event.id} (${event.routingKey}) not published (attempt ${attempts}): ${message}`,
      );
    }
  }
}
