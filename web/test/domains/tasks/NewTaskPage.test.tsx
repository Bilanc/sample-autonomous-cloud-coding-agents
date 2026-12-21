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

import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { MOCK_NOT_ONBOARDED_REPO } from '../../../src/mocks/handlers';
import { renderRoute } from '../../helpers/render';
import { mockData, server, TEST_API_BASE } from '../../helpers/server';

function fillRepo(value: string) {
  fireEvent.change(screen.getByRole('combobox', { name: 'Repository' }), { target: { value } });
}

describe('NewTaskPage', () => {
  it('checks the form before sending anything', async () => {
    renderRoute('/tasks/new');
    fireEvent.click(await screen.findByRole('button', { name: 'Start task' }));
    expect(await screen.findByText(/Enter the repository as owner\/name/)).toBeInTheDocument();
    expect(screen.getByText('Describe the change you want.')).toBeInTheDocument();
  });

  it('starts a described task and opens its page', async () => {
    let idempotencyKey: string | null = null;
    server.events.on('request:start', ({ request }) => {
      if (request.method === 'POST') idempotencyKey = request.headers.get('Idempotency-Key');
    });
    const { router } = renderRoute('/tasks/new');
    fillRepo('acme/web-frontend');
    fireEvent.change(screen.getByRole('textbox', { name: 'Describe the change' }), { target: { value: 'Fix the footer link' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));
    await waitFor(() => expect(router.state.location.pathname).toMatch(/^\/tasks\/01MOCK/));
    const created = mockData.tasks.at(-1);
    expect(created).toMatchObject({ repo: 'acme/web-frontend', task_description: 'Fix the footer link', issue_number: null });
    expect(idempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
    server.events.removeAllListeners();
  });

  it('starts a task from an issue number', async () => {
    renderRoute('/tasks/new?repo=acme%2Finfra');
    fireEvent.click(await screen.findByRole('radio', { name: 'Fix a GitHub issue' }));
    fireEvent.change(screen.getByRole('combobox', { name: 'Issue' }), { target: { value: '42' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));
    await waitFor(() => expect(mockData.tasks.at(-1)).toMatchObject({ repo: 'acme/infra', issue_number: 42, task_description: null }));
  });

  it('leaves the budget to the server when submitting a coding task without an override', async () => {
    // Given an issue with no task budget
    let body: unknown;
    server.events.on('request:start', async ({ request }) => {
      if (request.method === 'POST') body = await request.clone().json();
    });
    renderRoute('/tasks/new?repo=acme%2Finfra&issue=7');

    // When the user starts the task without changing the spending limit
    expect(await screen.findByText('Leave blank to use the repository budget, or $25 if none is set.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));

    // Then the console selects the coding workflow without overriding the repository budget
    await waitFor(() => expect(body).toEqual({ repo: 'acme/infra', workflow_ref: 'coding/new-task-v1', issue_number: 7 }));
    server.events.removeAllListeners();
  });

  it('lists the repository\'s open issues to pick from', async () => {
    renderRoute('/tasks/new?repo=acme%2Fpayments-api');
    fireEvent.click(await screen.findByRole('radio', { name: 'Fix a GitHub issue' }));
    const picker = screen.getByRole('combobox', { name: 'Issue' });
    const autosuggest = createWrapper(document.body).findAutosuggest(`[data-testid="issue-picker"]`)!;
    autosuggest.focus();
    fireEvent.change(picker, { target: { value: 'refund' } });
    await waitFor(() => expect(autosuggest.findDropdown().findOptions().length).toBeGreaterThan(0));
    autosuggest.selectSuggestionByValue('198');
    expect(picker).toHaveValue('198');
    expect(screen.getByText('#198: Refund webhook retries forever on 410')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));
    await waitFor(() => expect(mockData.tasks.at(-1)).toMatchObject({ repo: 'acme/payments-api', issue_number: 198 }));
  });

  it('falls back to typing the number when the deployment has no issue picker', async () => {
    renderRoute('/tasks/new?repo=acme%2Fpayments-api', { consoleApi: false });
    fireEvent.click(await screen.findByRole('radio', { name: 'Fix a GitHub issue' }));
    expect(await screen.findByRole('textbox', { name: 'Issue number' })).toBeInTheDocument();
  });

  it('submits the budget and ignores a turn limit in an old link', async () => {
    // Given a task link that still includes a turn limit
    let body: unknown;
    server.events.on('request:start', async ({ request }) => {
      if (request.method === 'POST') body = await request.clone().json();
    });
    renderRoute('/tasks/new?repo=acme%2Finfra&issue=7&max_turns=500');

    // When the user starts a task with a spending limit and tracing
    fireEvent.click(await screen.findByText('Spending limit and details (optional)'));
    fireEvent.change(screen.getByRole('textbox', { name: 'Spending limit (USD)' }), { target: { value: '$50' } });
    fireEvent.click(screen.getByRole('checkbox', { name: /Keep full details/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));

    // Then the task request includes the budget and trace option without the turn limit
    await waitFor(() => expect(body).toEqual({
      repo: 'acme/infra', workflow_ref: 'coding/new-task-v1', issue_number: 7, max_budget_usd: 50, trace: true,
    }));
    expect(mockData.tasks.at(-1)).toMatchObject({ max_budget_usd: 50, trace: true });
    server.events.removeAllListeners();
  });

  it('rejects a spending limit below the minimum', async () => {
    // Given a budget of zero
    renderRoute('/tasks/new?repo=acme%2Finfra&issue=7&max_budget_usd=0');

    // When the user tries to start the task
    fireEvent.click(await screen.findByRole('button', { name: 'Start task' }));

    // Then the form shows the supported budget range
    expect(await screen.findByText(/Enter an amount from \$0.01 to \$100/)).toBeInTheDocument();
  });

  it('pre-fills only the spending limit from an older retry link', async () => {
    // Given a retry link generated before the turn limit was removed
    const link = '/tasks/new?repo=acme%2Finfra&issue=7&max_turns=60&max_budget_usd=5';

    // When the user opens the link
    renderRoute(link);

    // Then the budget is visible and the turn limit is absent
    expect(await screen.findByRole('textbox', { name: 'Spending limit (USD)' })).toHaveValue('5');
    expect(screen.queryByRole('textbox', { name: 'Turn limit' })).not.toBeInTheDocument();
  });

  it('pre-fills from the link, e.g. "Try again"', async () => {
    renderRoute('/tasks/new?repo=acme%2Fdocs&description=Rewrite+the+guide');
    expect(await screen.findByRole('combobox', { name: 'Repository' })).toHaveValue('acme/docs');
    expect(screen.getByRole('textbox', { name: 'Describe the change' })).toHaveValue('Rewrite the guide');
  });

  it('explains a repository that is not set up yet', async () => {
    renderRoute('/tasks/new');
    fillRepo(MOCK_NOT_ONBOARDED_REPO);
    fireEvent.change(await screen.findByRole('textbox', { name: 'Describe the change' }), { target: { value: 'Anything' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));
    expect((await screen.findAllByText(/not set up for agents yet/)).length).toBeGreaterThan(0);
  });

  it('shows other API errors as they are', async () => {
    server.use(http.post(`${TEST_API_BASE}/tasks`, () => HttpResponse.json(
      { error: { code: 'RATE_LIMITED', message: 'Slow down.', request_id: 'r' } },
      { status: 429 },
    )));
    renderRoute('/tasks/new');
    fillRepo('acme/docs');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Describe the change' }), { target: { value: 'Anything' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start task' }));
    expect(await screen.findByText('Slow down.')).toBeInTheDocument();
  });
});
