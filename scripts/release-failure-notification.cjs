const { readdirSync, readFileSync } = require('node:fs');
const { join } = require('node:path');

const unsuccessful = new Set(['failure', 'cancelled', 'timed_out', 'action_required', 'startup_failure', 'stale']);
const rootJobs = new Set(['Prepare release candidate', 'Check resumable publication']);
const publishJobs = ['Commit and publish approved release', 'Resume publication'];
const releasedNotificationJob = 'Notify Slack - Released';
const failureNotificationJob = 'Notify Slack/PostHog - Release Failed';

const stepSucceeded = (job, name) => job?.steps?.some(step => step.name === name && step.conclusion === 'success') ?? false;

function readThreadTimestamp(directory, attempt) {
    if (!directory) return undefined;
    try {
        const entries = readdirSync(directory);
        // A single matching artifact is extracted straight into the directory.
        // Failed-job reruns reuse the approval thread from the latest earlier attempt.
        const files = entries.includes('thread-ts.txt')
            ? [join(directory, 'thread-ts.txt')]
            : entries
                .map(name => /^release-slack-thread-(\d+)$/.exec(name)?.[1])
                .filter(value => value && Number(value) <= attempt)
                .sort((a, b) => Number(b) - Number(a))
                .map(value => join(directory, `release-slack-thread-${value}`, 'thread-ts.txt'));
        if (files.length === 0) return undefined;
        const timestamp = readFileSync(files[0], 'utf8').trim();
        return /^\d+\.\d+$/.test(timestamp) ? timestamp : undefined;
    } catch (error) {
        if (error.code !== 'ENOENT') console.error('Could not read Slack thread:', error.message);
        return undefined;
    }
}

async function listRunJobs(github, context, run) {
    const attemptCount = Math.max(1, Number(run.run_attempt) || 1);
    const listAttempt = (attemptNumber) => github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
        ...context.repo,
        run_id: run.id,
        attempt_number: attemptNumber,
        per_page: 100,
    });

    const currentJobs = await listAttempt(attemptCount);
    if (currentJobs.length === 0 && run.conclusion === 'cancelled') {
        return { cancelledWithoutJobs: true, jobs: [], currentJobs: [], published: false, releasedNotified: false };
    }

    // Re-running all jobs restarts from the root job, superseding earlier attempts.
    // Partial reruns (e.g. re-run failed jobs) omit earlier successful jobs, so walk back to
    // the most recent root attempt to reconstruct the active run state. Ignore skipped jobs,
    // since GitHub includes the inactive normal/resume branch with conclusion: 'skipped'.
    const ranRootJob = (attemptJobs) => attemptJobs.some(job => rootJobs.has(job.name) && job.conclusion !== 'skipped');
    const activeAttempts = [currentJobs];
    if (!ranRootJob(currentJobs)) {
        for (let attemptNumber = attemptCount - 1; attemptNumber >= 1; attemptNumber -= 1) {
            const attemptJobs = await listAttempt(attemptNumber);
            activeAttempts.unshift(attemptJobs);
            if (ranRootJob(attemptJobs)) {
                break;
            }
        }
    }

    const latestByName = new Map();
    let published = false;
    let releasedNotified = false;
    for (const attemptJobs of activeAttempts) {
        for (const job of attemptJobs) {
            latestByName.set(job.name, job);
            if (publishJobs.includes(job.name) && job.conclusion === 'success') {
                published = true;
            }
            if (job.name === releasedNotificationJob && job.conclusion === 'success') {
                releasedNotified = true;
            }
        }
    }

    return {
        cancelledWithoutJobs: false,
        jobs: Array.from(latestByName.values()),
        currentJobs,
        published,
        releasedNotified,
    };
}

module.exports = async function releaseFailureNotification({ github, context, channel, threadDirectory }) {
    const run = context.payload.workflow_run;
    const threadTs = readThreadTimestamp(threadDirectory, run.run_attempt);
    const destination = { channel, ...(threadTs ? { thread_ts: threadTs } : {}) };
    let inspected;
    try {
        inspected = await listRunJobs(github, context, run);
    } catch (error) {
        console.error('Failed to inspect release jobs:', error.status ?? error.name, error.message);
        return {
            ...destination,
            text: [
                `⚠️ Could not inspect release jobs for \`${context.repo.owner}/${context.repo.repo}\` (attempt ${run.run_attempt}).`,
                'Please check this release manually; individual job results are unavailable.',
                `<${run.html_url}|View release logs> (run: ${run.conclusion})`,
            ].join('\n'),
            unfurl_links: false,
            unfurl_media: false,
        };
    }

    if (inspected.cancelledWithoutJobs) {
        return null;
    }

    const { jobs, currentJobs, published, releasedNotified } = inspected;
    const failedJobs = jobs.filter(job => unsuccessful.has(job.conclusion));
    const failureNotification = currentJobs.find(job => job.name === failureNotificationJob);
    const rejectionDelivered = stepSucceeded(failureNotification, 'Notify Slack - Rejected');
    const alreadyReported = job => !published && publishJobs.includes(job.name) && rejectionDelivered && job.steps?.length === 0;
    const releasedNotification = jobs.find(job => job.name === releasedNotificationJob);

    const problems = failedJobs
        .filter(job => !alreadyReported(job))
        .map(job => `• <${job.html_url}|${job.name}>: ${job.conclusion}`);

    if (!published && run.conclusion !== 'success' && failedJobs.length === 0) {
        const expectedPublishJob = jobs.some(job => job.name === 'Check resumable publication' && job.conclusion !== 'skipped')
            ? 'Resume publication'
            : publishJobs[0];
        if (!jobs.some(job => publishJobs.includes(job.name) && job.conclusion !== 'skipped')) {
            problems.push(`• ${expectedPublishJob}: never ran`);
        }
    }

    if (published && !releasedNotified && !failedJobs.includes(releasedNotification)) {
        problems.push('• The released Slack notification did not run.');
    }

    if (problems.length === 0 && (run.conclusion === 'success' || failedJobs.length > 0)) {
        return null;
    }

    return {
        ...destination,
        text: [
            published
                ? `⚠️ GitHub release published; follow-up problems for \`${context.repo.owner}/${context.repo.repo}\` (attempt ${run.run_attempt}).`
                : `❌ Release process failed or was cancelled for \`${context.repo.owner}/${context.repo.repo}\` (attempt ${run.run_attempt}).`,
            ...problems,
            `<${run.html_url}|View release logs> (run: ${run.conclusion})`,
        ].join('\n'),
        unfurl_links: false,
        unfurl_media: false,
    };
};
