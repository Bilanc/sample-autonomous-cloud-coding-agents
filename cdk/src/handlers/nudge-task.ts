/**
 *  MIT No Attribution
 *
 *  Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
 *
 *  Permission is hereby granted, free of charge, to any person obtaining a copy of
 *  the Software without restriction, including without limitation the rights to
 *  use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
 *  the Software, and to permit persons to whom the Software is furnished to do so.
 *
 *  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 *  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 *  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 *  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 *  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 *  OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 *  SOFTWARE.
 */

import { BedrockAgentCoreClient, InvokeAgentRuntimeCommand } from '@aws-sdk/client-bedrock-agentcore';
import { GetCommand } from '@aws-sdk/lib-dynamodb';
import type { APIGatewayProxyEvent, APIGatewayProxyResult } from 'aws-lambda';
import { ulid } from 'ulid';
import { TaskStatus, TERMINAL_STATUSES } from '../constructs/task-status';
import { canAccessSession, extractUserId } from './shared/gateway';
import { logger } from './shared/logger';
import { prepareNudge, submitNudge } from './shared/nudge-core';
import { ErrorCode, errorResponse, successResponse } from './shared/response';
import { NUDGE_MAX_MESSAGE_LENGTH, type NudgeRequest, type NudgeResponse, type TaskRecord } from './shared/types';
import { makeClient, makeDocClient } from './shared/ua';

const ddb = makeDocClient();
const agentCore = makeClient(BedrockAgentCoreClient, {
  // A lost acknowledgement must not trigger a second delivery.
  maxAttempts: 1,
  // Leave time for screening and an error response in the 15s handler.
  requestHandler: { requestTimeout: 10_000, throwOnRequestTimeout: true },
});
const TASK_TABLE_NAME = process.env.TASK_TABLE_NAME;
const NUDGES_TABLE_NAME = process.env.NUDGES_TABLE_NAME;
if (!TASK_TABLE_NAME || !NUDGES_TABLE_NAME) {
  throw new Error(
    'nudge-task handler requires TASK_TABLE_NAME and NUDGES_TABLE_NAME env vars to be set',
  );
}
const RATE_LIMIT_PER_MINUTE = Number(process.env.NUDGE_RATE_LIMIT_PER_MINUTE ?? '10');

/**
 * POST /v1/tasks/{task_id}/nudge — submit a steering message to a running agent.
 *
 * Flow: auth → validate → access → state → guardrail → rate-limit → deliver.
 *
 * Note ordering: guardrail screening runs BEFORE the rate-limit counter
 * increment so that a guardrail-blocked message does NOT consume a slot in
 * the user's per-minute budget. ApplyGuardrail is cheap compared to DDB,
 * and the user-facing UX of "accidentally blocked, lost a slot" is worse
 * than the alternative. Authenticated users are already rate-limited
 * upstream by API Gateway / Cognito.
 *
 * Returns 202 with the nudge_id once the live session or the nudge queue accepts it.
 * @param event - the API Gateway proxy event.
 * @returns the API Gateway proxy result.
 */
export async function handler(event: APIGatewayProxyEvent): Promise<APIGatewayProxyResult> {
  const requestId = ulid();

  try {
    // 1. Auth
    const userId = extractUserId(event);
    if (!userId) {
      return errorResponse(401, ErrorCode.UNAUTHORIZED, 'Missing or invalid authentication.', requestId);
    }

    // 2. Path param
    const taskId = event.pathParameters?.task_id;
    if (!taskId) {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, 'Missing task_id path parameter.', requestId);
    }

    // 3. Body validation
    let parsed: NudgeRequest | null = null;
    try {
      parsed = event.body ? JSON.parse(event.body) as NudgeRequest : null;
    } catch {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, 'Request body must be valid JSON.', requestId);
    }
    if (!parsed || typeof parsed.message !== 'string') {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, 'Missing required field: message (string).', requestId);
    }
    const trimmedMessage = parsed.message.trim();
    if (trimmedMessage.length === 0) {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, 'Field "message" must be a non-empty string.', requestId);
    }

    // 4. Session access + state check
    const getResult = await ddb.send(new GetCommand({
      TableName: TASK_TABLE_NAME,
      Key: { task_id: taskId },
      ConsistentRead: true,
    }));
    if (!getResult.Item) {
      return errorResponse(404, ErrorCode.TASK_NOT_FOUND, `Task ${taskId} not found.`, requestId);
    }
    const record = getResult.Item as TaskRecord;
    if (!canAccessSession(event, record)) {
      return errorResponse(403, ErrorCode.FORBIDDEN, 'You do not have access to this task.', requestId);
    }
    if (TERMINAL_STATUSES.includes(record.status)) {
      return errorResponse(
        409,
        ErrorCode.TASK_ALREADY_TERMINAL,
        `Task ${taskId} is in terminal state ${record.status}; cannot accept nudges.`,
        requestId,
      );
    }

    if (record.interactive && (
      record.compute_type !== 'agentcore' || !record.session_id || !record.agent_runtime_arn
      || (record.status !== TaskStatus.RUNNING && record.status !== TaskStatus.AWAITING_APPROVAL)
    )) {
      return errorResponse(409, ErrorCode.SERVICE_UNAVAILABLE, 'Session is unavailable.', requestId);
    }

    const message = record.interactive ? parsed.message : trimmedMessage;
    if (!record.interactive && message.length > NUDGE_MAX_MESSAGE_LENGTH) {
      return errorResponse(
        400,
        ErrorCode.VALIDATION_ERROR,
        `Field "message" exceeds maximum length of ${NUDGE_MAX_MESSAGE_LENGTH} characters.`,
        requestId,
      );
    }

    // Both paths screen and rate-limit the message. Only non-interactive tasks poll the queue.
    const submit = record.interactive ? prepareNudge : submitNudge;
    const result = await submit({
      ddb,
      nudgesTableName: NUDGES_TABLE_NAME!,
      taskId,
      userId,
      message,
      rateLimitPerMinute: RATE_LIMIT_PER_MINUTE,
    });
    if (result.kind === 'blocked') {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, result.reason, requestId);
    }
    if (result.kind === 'screening_unavailable') {
      logger.error('Guardrail screening failed for nudge (fail-closed)', {
        task_id: taskId,
        request_id: requestId,
        error: result.error,
      });
      return errorResponse(
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
        'Content screening is temporarily unavailable.',
        requestId,
      );
    }
    if (result.kind === 'rate_limited') {
      return errorResponse(
        429,
        ErrorCode.RATE_LIMIT_EXCEEDED,
        `Rate limit exceeded: at most ${result.limitPerMinute} nudges per minute per task.`,
        requestId,
      );
    }
    const { nudgeId, submittedAt: nowIso } = result;

    if (record.interactive) {
      try {
        const reply = await agentCore.send(new InvokeAgentRuntimeCommand({
          agentRuntimeArn: record.agent_runtime_arn,
          runtimeSessionId: record.session_id,
          // The session belongs to its opener, even when a teammate replies.
          runtimeUserId: record.user_id,
          contentType: 'application/json',
          accept: 'application/json',
          payload: new TextEncoder().encode(JSON.stringify({
            input: { action: 'reply', task_id: taskId, message, message_id: nudgeId, user_id: userId },
          })),
        }));
        if (reply.statusCode !== 200 || !reply.response) throw new Error('Missing reply acknowledgement');
        const { output } = JSON.parse(await reply.response.transformToString());
        if (output?.accepted === false && output.reason === 'session_unavailable') {
          return errorResponse(409, ErrorCode.SERVICE_UNAVAILABLE, 'Session is unavailable.', requestId);
        }
        if (output?.accepted !== true || output.message_id !== nudgeId) throw new Error('Invalid reply acknowledgement');
      } catch (err) {
        logger.error('Failed to deliver session reply', {
          task_id: taskId,
          request_id: requestId,
          error_name: err instanceof Error ? err.name : 'UnknownError',
        });
        return errorResponse(503, ErrorCode.SERVICE_UNAVAILABLE, 'Could not confirm reply delivery.', requestId);
      }
    }

    logger.info('Nudge submitted', {
      task_id: taskId,
      nudge_id: nudgeId,
      user_id: userId,
      request_id: requestId,
      message_length: message.length,
    });

    return successResponse(202, {
      task_id: taskId,
      nudge_id: nudgeId,
      submitted_at: nowIso,
    } satisfies NudgeResponse, requestId);
  } catch (err) {
    logger.error('Failed to submit nudge', {
      error: err instanceof Error ? err.message : String(err),
      request_id: requestId,
    });
    return errorResponse(500, ErrorCode.INTERNAL_ERROR, 'Internal server error.', requestId);
  }
}
