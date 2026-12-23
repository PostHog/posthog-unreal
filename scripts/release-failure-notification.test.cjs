const test = require('node:test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const assert = require('node:assert/strict');
const releaseFailureNotification = require('./release-failure-notification.cjs');

const prepareName = 'Prepare release candidate';
const resumeCheckName = 'Check resumable publication';
const publishName = 'Commit and publish approved release';
const resumePublishName = 'Resume publication';
const releasedName = 'Notify Slack - Released';
const failedNoticeName = 'Notify Slack/PostHog - Release Failed';

const job = (name, conclusion, steps = [{ name: 'Set up job', conclusion: 'success' }]) => ({
    name,
    conclusion,
    steps,
    html_url: `https://github.com/PostHog/posthog-unreal/actions/runs/1/job/${name.length}`,
});

const step = (name, conclusion) => ({ name, conclusion });

async function run({ conclusion, jobs, jobsByAttempt, threadDirectory, attempt = 1 }) {
    const github = {
        paginate: async (_fn, params) => (jobsByAttempt ? (jobsByAttempt[params.attempt_number] ?? []) : jobs),
        rest: { actions: { listJobsForWorkflowRunAttempt: () => {} } },
    };
    const context = {
        repo: { owner: 'PostHog', repo: 'posthog-unreal' },
        payload: {
            workflow_run: {
                id: 1,
                run_attempt: attempt,
                conclusion,
                html_url: 'https://github.com/PostHog/posthog-unreal/actions/runs/1',
            },
        },
    };
    return releaseFailureNotification({ github, context, channel: 'C123', threadDirectory });
}

test('stays quiet when the run succeeded', async () => {
    const result = await run({
        conclusion: 'success',
        jobs: [
            job(prepareName, 'success'),
            job(publishName, 'success'),
            job(releasedName, 'success'),
        ],
    });
    assert.equal(result, null);
});

test('alerts when a job failed', async () => {
    const result = await run({
        conclusion: 'failure',
        jobs: [job(publishName, 'failure'), job(failedNoticeName, 'success')],
    });
    assert.equal(result.channel, 'C123');
    assert.match(result.text, /Release process failed or was cancelled/);
    assert.match(result.text, new RegExp(`\\|${publishName}>: failure`));
});

test('stays quiet when the approval was rejected and the reply was delivered', async () => {
    const result = await run({
        conclusion: 'failure',
        jobs: [
            job(publishName, 'failure', []),
            job(failedNoticeName, 'success', [step('Notify Slack - Rejected', 'success')]),
        ],
    });
    assert.equal(result, null);
});

test('stays quiet when a resume approval was rejected and the reply was delivered', async () => {
    const result = await run({
        conclusion: 'failure',
        jobs: [
            job(resumeCheckName, 'success'),
            job(resumePublishName, 'failure', []),
            job(failedNoticeName, 'success', [step('Notify Slack - Rejected', 'success')]),
        ],
    });
    assert.equal(result, null);
});

test('stays quiet for a cancelled run with no jobs', async () => {
    const result = await run({ conclusion: 'cancelled', jobs: [] });
    assert.equal(result, null);
});

test('alerts when the release exists but the released notice was skipped', async () => {
    const result = await run({
        conclusion: 'success',
        jobs: [job(publishName, 'success'), job(releasedName, 'skipped', [])],
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /released Slack notification did not run/);
});

test('alerts when a failed run stopped before publishing', async () => {
    const result = await run({
        conclusion: 'failure',
        jobs: [job(prepareName, 'success')],
    });
    assert.match(result.text, /Release process failed or was cancelled/);
    assert.match(result.text, new RegExp(`${publishName}: never ran`));
});

test('alerts when a failed resume run stopped before resuming publication', async () => {
    const result = await run({
        conclusion: 'failure',
        jobs: [job(resumeCheckName, 'success')],
    });
    assert.match(result.text, /Release process failed or was cancelled/);
    assert.match(result.text, new RegExp(`${resumePublishName}: never ran`));
});

test('falls back to a manual-check alert when job inspection fails', async () => {
    const github = {
        paginate: async () => {
            throw Object.assign(new Error('API timeout'), { status: 503 });
        },
        rest: { actions: { listJobsForWorkflowRunAttempt: () => {} } },
    };
    const context = {
        repo: { owner: 'PostHog', repo: 'posthog-unreal' },
        payload: {
            workflow_run: {
                id: 1,
                run_attempt: 1,
                conclusion: 'failure',
                html_url: 'https://github.com/PostHog/posthog-unreal/actions/runs/1',
            },
        },
    };
    const result = await releaseFailureNotification({ github, context, channel: 'C123' });
    assert.equal(result.channel, 'C123');
    assert.match(result.text, /Could not inspect release jobs/);
});

const failedRun = { conclusion: 'failure', jobs: [job(publishName, 'failure'), job(failedNoticeName, 'success')] };

function threadDirectory(layout) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'thread-'));
    for (const [file, value] of Object.entries(layout)) {
        fs.mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
        fs.writeFileSync(path.join(dir, file), value);
    }
    return dir;
}

test('replies in the thread when a lone artifact is extracted flat', async (t) => {
    const dir = threadDirectory({ 'thread-ts.txt': '1700000000.123456\n' });
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const result = await run({ ...failedRun, threadDirectory: dir });
    assert.equal(result.thread_ts, '1700000000.123456');
});

test('picks the newest attempt not above the current one from subdirectories', async (t) => {
    const dir = threadDirectory({
        'release-slack-thread-1/thread-ts.txt': '1700000001.000001',
        'release-slack-thread-2/thread-ts.txt': '1700000002.000002',
        'release-slack-thread-3/thread-ts.txt': '1700000003.000003',
    });
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const result = await run({ ...failedRun, threadDirectory: dir, attempt: 2 });
    assert.equal(result.thread_ts, '1700000002.000002');
});

test('preserves published status when a failed-job rerun excludes the earlier successful publish job', async () => {
    const result = await run({
        conclusion: 'failure',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(publishName, 'success'),
                job(releasedName, 'failure'),
            ],
            2: [
                {
                    ...job(releasedName, 'failure'),
                    html_url: 'https://github.com/PostHog/posthog-unreal/actions/runs/1/job/202',
                },
            ],
        },
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /\(attempt 2\)/);
    assert.match(result.text, /\/job\/202\|Notify Slack - Released>: failure/);
    assert.doesNotMatch(result.text, /Release process failed or was cancelled/);
});

test('preserves published status across failed-job reruns for resumed publications', async () => {
    const result = await run({
        conclusion: 'failure',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(resumeCheckName, 'success'),
                job(resumePublishName, 'success'),
                job(releasedName, 'failure'),
            ],
            2: [
                job(releasedName, 'failure'),
            ],
        },
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /Notify Slack - Released>: failure/);
});

test('alerts on a rerun when publish succeeded earlier and the retried released notice was skipped', async () => {
    const result = await run({
        conclusion: 'success',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(publishName, 'success'),
                job(releasedName, 'failure'),
            ],
            2: [
                job(releasedName, 'skipped', []),
            ],
        },
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /released Slack notification did not run/);
});

test('stays quiet when a failed-job rerun succeeds and delivers the released notice', async () => {
    const result = await run({
        conclusion: 'success',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(publishName, 'success'),
                job(releasedName, 'failure'),
            ],
            2: [
                job(releasedName, 'success'),
            ],
        },
    });
    assert.equal(result, null);
});

test('does not leak superseded verify failures into a full rerun that succeeded with no pending intents', async () => {
    const result = await run({
        conclusion: 'success',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job('verify / rust-ffi (macos-latest)', 'failure'),
                job(failedNoticeName, 'success'),
            ],
            2: [
                job(prepareName, 'success'),
            ],
        },
    });
    assert.equal(result, null);
});

test('does not leak superseded verify failures when a full rerun fails in prepare', async () => {
    const result = await run({
        conclusion: 'failure',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job('verify / rust-ffi (macos-latest)', 'failure'),
                job(failedNoticeName, 'success'),
            ],
            2: [
                job(prepareName, 'failure'),
                job(failedNoticeName, 'success'),
            ],
        },
    });
    assert.match(result.text, /Prepare release candidate>: failure/);
    assert.doesNotMatch(result.text, /rust-ffi \(macos-latest\)/);
});

test('stays quiet when a full rerun after a published and notified release skips downstream jobs', async () => {
    const result = await run({
        conclusion: 'success',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(publishName, 'success'),
                job(releasedName, 'success'),
            ],
            2: [
                job(prepareName, 'success'),
                job(publishName, 'skipped', []),
                job(releasedName, 'skipped', []),
            ],
        },
    });
    assert.equal(result, null);
});

test('stops walking back at the most recent full rerun during a subsequent partial rerun', async () => {
    const result = await run({
        conclusion: 'failure',
        attempt: 3,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job('verify / rust-ffi (macos-latest)', 'failure'),
            ],
            2: [
                job(prepareName, 'success'),
                job(publishName, 'success'),
                job(releasedName, 'failure'),
            ],
            3: [
                job(releasedName, 'failure'),
            ],
        },
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /Notify Slack - Released>: failure/);
    assert.doesNotMatch(result.text, /rust-ffi \(macos-latest\)/);
});

test('falls back to a manual-check alert if inspecting an earlier attempt fails', async () => {
    const github = {
        paginate: async (_fn, params) => {
            if (params.attempt_number === 2) return [job(releasedName, 'failure')];
            throw Object.assign(new Error('API timeout'), { status: 503 });
        },
        rest: { actions: { listJobsForWorkflowRunAttempt: () => {} } },
    };
    const context = {
        repo: { owner: 'PostHog', repo: 'posthog-unreal' },
        payload: {
            workflow_run: {
                id: 1,
                run_attempt: 2,
                conclusion: 'failure',
                html_url: 'https://github.com/PostHog/posthog-unreal/actions/runs/1',
            },
        },
    };
    const result = await releaseFailureNotification({ github, context, channel: 'C123' });
    assert.match(result.text, /Could not inspect release jobs/);
});

test('ignores skipped opposite-branch root and publish jobs on partial reruns', async () => {
    const result = await run({
        conclusion: 'failure',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(resumeCheckName, 'skipped', []),
                job(publishName, 'success'),
                job(resumePublishName, 'skipped', []),
                job(releasedName, 'failure'),
            ],
            2: [
                job(resumeCheckName, 'skipped', []),
                job(resumePublishName, 'skipped', []),
                job(releasedName, 'failure'),
            ],
        },
    });
    assert.match(result.text, /GitHub release published; follow-up problems/);
    assert.match(result.text, /Notify Slack - Released>: failure/);
});

test('reports the active publish job as never ran even when opposite-branch jobs are skipped', async () => {
    const normal = await run({
        conclusion: 'failure',
        jobs: [
            job(prepareName, 'success'),
            job(resumeCheckName, 'skipped', []),
            job(publishName, 'skipped', []),
            job(resumePublishName, 'skipped', []),
        ],
    });
    assert.match(normal.text, /Release process failed or was cancelled/);
    assert.match(normal.text, new RegExp(`${publishName}: never ran`));

    const resumed = await run({
        conclusion: 'failure',
        jobs: [
            job(prepareName, 'skipped', []),
            job(resumeCheckName, 'success'),
            job(publishName, 'skipped', []),
            job(resumePublishName, 'skipped', []),
        ],
    });
    assert.match(resumed.text, /Release process failed or was cancelled/);
    assert.match(resumed.text, new RegExp(`${resumePublishName}: never ran`));
});

test('does not inherit Attempt 1 rejection delivery when Attempt 2 publish is cancelled', async () => {
    const result = await run({
        conclusion: 'cancelled',
        attempt: 2,
        jobsByAttempt: {
            1: [
                job(prepareName, 'success'),
                job(publishName, 'failure', []),
                job(failedNoticeName, 'success', [step('Notify Slack - Rejected', 'success')]),
            ],
            2: [
                job(publishName, 'cancelled', []),
            ],
        },
    });
    assert.ok(result, 'expected a cancellation alert on attempt 2');
    assert.match(result.text, /Release process failed or was cancelled/);
    assert.match(result.text, new RegExp(`\\|${publishName}>: cancelled`));
});
