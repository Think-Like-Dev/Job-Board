import { Injectable, Logger } from '@nestjs/common';
import { InjectRepository } from '@mikro-orm/nestjs';
import { type EntityManager, EntityRepository, raw } from '@mikro-orm/core';
import { EntityManager as PostgreSqlEntityManager } from '@mikro-orm/postgresql';
import { AiScoreFailureCode, AiScoreStatus } from '@common/constants/enums';
import {
  ApplicationAiScore,
  ApplicationAiScoreSchema,
} from './application-ai-score.schema';
import { toApplicationAiScoreDto } from './dto/ai-score-response.dto';
import {
  ScoringCompletedMessageDto,
  ScoringFailedMessageDto,
  ScoringMode,
} from './dto/scoring-result.dto';
import { AiScoreEventsService } from './ai-score-events.service';

/**
 * The recruiter-facing view of the AI service's assessment.
 *
 * The AI service owns the real match. This service only stores what the
 * `scoring.completed` event carries and hands it to the recruiter API.
 *
 * Two rules keep the projection honest:
 *
 * 1. A result never overwrites a newer one. The events carry the moment they
 *    happened, and a result that is older than what is stored is dropped. The
 *    broker delivers at least once, so the same result can arrive twice; the
 *    second copy changes nothing.
 * 2. A failure never erases a score. If the AI gave up on a run, the row says
 *    so, but a score that already arrived stays.
 */
@Injectable()
export class AiScoringProjectionService {
  private readonly logger = new Logger(AiScoringProjectionService.name);

  constructor(
    @InjectRepository(ApplicationAiScoreSchema)
    private readonly repository: EntityRepository<ApplicationAiScore>,
    private readonly em: PostgreSqlEntityManager,
    private readonly events: AiScoreEventsService,
  ) {}

  /**
   * Marks an application as waiting for its score.
   *
   * Runs in the caller's transaction, next to the event that asks for the
   * score, so the recruiter sees "scoring" from the moment the application
   * is submitted. A score that is already there is cleared: it belongs to
   * the previous run and would be stale.
   */
  async markPending(
    em: EntityManager,
    application: { id: string; candidateId: string; jobId: string },
  ): Promise<void> {
    await this.scoreQueryBuilder(em)
      .insert({
        applicationId: application.id,
        candidateId: application.candidateId,
        jobId: application.jobId,
        status: AiScoreStatus.PENDING,
        score: null,
        componentScores: null,
        matchingSkills: null,
        missingSkills: null,
        aiSummary: null,
        strengths: null,
        risks: null,
        interviewQuestions: null,
        knockoutReason: null,
        failureReason: null,
        failureCode: null,
        failureMessage: null,
        eventId: null,
        scoredAt: null,
        createdAt: raw('now()'),
        updatedAt: raw('now()'),
      })
      .onConflict('applicationId')
      .merge([
        'status',
        'score',
        'componentScores',
        'matchingSkills',
        'missingSkills',
        'aiSummary',
        'strengths',
        'risks',
        'interviewQuestions',
        'knockoutReason',
        'failureReason',
        'failureCode',
        'failureMessage',
        'eventId',
        'scoredAt',
        'updatedAt',
      ])
      .execute();
  }

  /** Writes a finished assessment. */
  async applyCompleted(message: ScoringCompletedMessageDto): Promise<void> {
    const status = this.resolveStatus(message);

    await this.scoreQueryBuilder(this.em)
      .insert({
        applicationId: message.applicationId,
        candidateId: message.candidateId,
        jobId: message.jobId,
        status,
        score: String(message.score),
        componentScores: message.componentScores ?? {},
        matchingSkills: message.matchingSkills ?? [],
        missingSkills: message.missingSkills ?? [],
        aiSummary: message.aiSummary ?? null,
        strengths: message.strengths ?? [],
        risks: message.risks ?? [],
        interviewQuestions: message.interviewQuestions ?? [],
        knockoutReason: message.knockoutReason ?? null,
        failureReason: null,
        failureCode: null,
        failureMessage: null,
        eventId: message.eventId,
        scoredAt: this.toTimestamp(message.occurredAt),
        createdAt: raw('now()'),
        updatedAt: raw('now()'),
      })
      .onConflict('applicationId')
      .merge([
        'status',
        'score',
        'componentScores',
        'matchingSkills',
        'missingSkills',
        'aiSummary',
        'strengths',
        'risks',
        'interviewQuestions',
        'knockoutReason',
        'failureReason',
        'failureCode',
        'failureMessage',
        'eventId',
        'scoredAt',
        'updatedAt',
      ])
      .where(
        '"application_ai_scores"."scored_at" IS NULL OR "application_ai_scores"."scored_at" <= EXCLUDED."scored_at"',
      )
      .execute();

    await this.notifyStored(message.applicationId, message.eventId);
  }

  /** Records that the AI gave up. Never erases a score that already arrived. */
  async applyFailed(message: ScoringFailedMessageDto): Promise<void> {
    await this.scoreQueryBuilder(this.em)
      .insert({
        applicationId: message.applicationId,
        candidateId: message.candidateId,
        jobId: message.jobId,
        status: AiScoreStatus.FAILED,
        failureReason: message.reason ?? null,
        failureCode: message.code ?? AiScoreFailureCode.SCORING_FAILED,
        failureMessage: message.message ?? null,
        eventId: message.eventId,
        scoredAt: this.toTimestamp(message.occurredAt),
        createdAt: raw('now()'),
        updatedAt: raw('now()'),
      })
      .onConflict('applicationId')
      .merge([
        'status',
        'failureReason',
        'failureCode',
        'failureMessage',
        'eventId',
        'scoredAt',
        'updatedAt',
      ])
      .where(
        '"application_ai_scores"."status" IN (?, ?) AND ("application_ai_scores"."scored_at" IS NULL OR "application_ai_scores"."scored_at" <= EXCLUDED."scored_at")',
        [AiScoreStatus.PENDING, AiScoreStatus.FAILED],
      )
      .execute();

    await this.notifyStored(message.applicationId, message.eventId);
  }

  /**
   * Removes the "waiting for the score" marker of an application.
   *
   * Used when the application is withdrawn: the score will never arrive, so
   * the recruiter should not be told it is on its way. A score that already
   * arrived stays - it is part of the history of the application.
   */
  async clearPending(em: EntityManager, applicationId: string): Promise<void> {
    await this.scoreQueryBuilder(em)
      .delete({ applicationId, status: AiScoreStatus.PENDING })
      .execute();
  }

  private scoreQueryBuilder(em: EntityManager) {
    return (em as PostgreSqlEntityManager).createQueryBuilder(
      ApplicationAiScoreSchema,
    );
  }

  /**
   * Tells the open drawers of an application what was just stored.
   *
   * The row is read back, so the notification carries exactly what the
   * recruiter API returns, and a result that lost the race against a newer
   * one is not announced: the stored row no longer points at its event.
   */
  private async notifyStored(
    applicationId: string,
    eventId: string,
  ): Promise<void> {
    try {
      // The consumer runs outside a request, so it has no EntityManager
      // context: `this.em` is the global one, and reading through it would
      // use a shared identity map (and reject the `refresh`). A fork has its
      // own context and reads the row the way the recruiter API will.
      const em = this.em.fork();
      const stored = await em.findOne(ApplicationAiScoreSchema, {
        applicationId,
      });

      if (!stored || stored.eventId !== eventId) {
        return;
      }

      const assessment = toApplicationAiScoreDto(stored);
      if (assessment) {
        this.events.publish(applicationId, assessment);
      }
    } catch (error) {
      // The row is written; a drawer that cannot be told is not a failure of
      // the scoring itself.
      this.logger.warn(
        `Could not notify the streams of application ${applicationId}: ${
          error instanceof Error ? error.message : String(error)
        }`,
      );
    }
  }

  /** The assessment of one application, if there is one. */
  async findByApplicationId(
    applicationId: string,
  ): Promise<ApplicationAiScore | null> {
    return this.repository.findOne({ applicationId });
  }

  /** The assessments of many applications, keyed by application id. */
  async findByApplicationIds(
    applicationIds: string[],
  ): Promise<Map<string, ApplicationAiScore>> {
    if (!applicationIds.length) {
      return new Map();
    }

    const rows = await this.repository.find({
      applicationId: { $in: applicationIds },
    });

    return new Map(rows.map((row) => [row.applicationId, row]));
  }

  /**
   * Whether the result carries a narrative or only the number.
   *
   * The AI service says so in `mode`. An older service does not send the
   * field, and then the answer comes from the narrative itself: no summary,
   * no strengths, no risks and no questions means the score is all there is.
   */
  private resolveStatus(message: ScoringCompletedMessageDto): AiScoreStatus {
    if (message.mode === ScoringMode.SCORE_ONLY) {
      return AiScoreStatus.SCORE_ONLY;
    }
    if (message.mode === ScoringMode.SCORED) {
      return AiScoreStatus.SCORED;
    }

    const hasNarrative =
      Boolean(message.aiSummary?.trim()) ||
      Boolean(message.strengths?.length) ||
      Boolean(message.risks?.length) ||
      Boolean(message.interviewQuestions?.length);

    return hasNarrative ? AiScoreStatus.SCORED : AiScoreStatus.SCORE_ONLY;
  }

  private toTimestamp(value: string): Date | null {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
}
