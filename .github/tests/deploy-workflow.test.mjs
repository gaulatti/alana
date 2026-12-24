import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {parse} from 'yaml';
import {allowed, evaluate} from './workflow-expressions.mjs';

// deploy.yml (alana#46-2): its gates run through GitHub's expression engine, and its
// live-session step runs in bash against a fake kubectl. No cluster is contacted.
const root = fileURLToPath(new URL('../../', import.meta.url));
const deploy = parse(readFileSync(join(root, '.github/workflows/deploy.yml'), 'utf8'));
const ci = parse(readFileSync(join(root, '.github/workflows/ci.yml'), 'utf8'));
const DIGEST = `sha256:${'b'.repeat(64)}`;
const HEAD = 'c'.repeat(40);

function context({event = 'push', ref = 'refs/heads/main', build = 'success', digest = DIGEST} = {}) {
  return {
    github: {event_name: event, ref, sha: HEAD, repository: 'gaulatti/alana', event: {}},
    needs: {build: {result: build, outputs: {digest}}},
  };
}
const runs = (job, options) => allowed(deploy.jobs[job].if, context(options));
const step = name => deploy.jobs.deploy.steps.find(s => s.name === name);

test('the workflow starts on a push to main, or by dispatch, without waiting on CI', () => {
  assert.deepEqual(Object.keys(deploy.on).sort(), ['push', 'workflow_dispatch']);
  assert.deepEqual(deploy.on.push, {branches: ['main']});
  assert.ok(!JSON.stringify(deploy).includes(ci.name), 'no CI gate: CI is disabled');
});

test('a push to main builds and deploys the pushed commit', () => {
  assert.equal(runs('build', {}), true);
  assert.equal(runs('deploy', {}), true);
  assert.equal(evaluate(deploy.env.SHIP_SHA, context()).coerceString(), HEAD);
  assert.equal(deploy.jobs.build.steps[0].with.ref, '${{ env.SHIP_SHA }}');
  assert.equal(deploy.jobs.deploy.steps[0].with.ref, '${{ env.SHIP_SHA }}');
});

test('other branches and other events never build', () => {
  assert.equal(runs('build', {ref: 'refs/heads/policy-install/pr-24'}), false);
  for (const event of ['pull_request', 'pull_request_target', 'issue_comment', 'workflow_run']) assert.equal(runs('build', {event}), false, event);
});

test('a dispatch deploys main only', () => {
  assert.equal(runs('build', {event: 'workflow_dispatch'}), true);
  assert.equal(runs('build', {event: 'workflow_dispatch', ref: 'refs/heads/feature'}), false);
  assert.equal(evaluate(deploy.env.SHIP_SHA, context({event: 'workflow_dispatch'})).coerceString(), HEAD);
});

test('a failed build or a build without a digest never deploys', () => {
  assert.equal(runs('deploy', {build: 'failure'}), false);
  assert.equal(runs('deploy', {digest: ''}), false);
});

test('the build pushes to GHCR and hands its digest to the deploy', () => {
  const build = deploy.jobs.build;
  assert.equal(deploy.env.IMAGE, 'ghcr.io/${{ github.repository }}');
  assert.equal(build.permissions.packages, 'write');
  const push = build.steps.find(s => s.id === 'build');
  assert.equal(push.uses, 'docker/build-push-action@v6');
  assert.equal(push.with.push, true);
  assert.equal(push.with.platforms, 'linux/amd64');
  assert.equal(build.outputs.digest, '${{ steps.build.outputs.digest }}');
  assert.equal(deploy.jobs.deploy.needs, 'build');
});

test('the deploy runs on a GitHub-hosted runner in production and applies the overlay pinned by digest', () => {
  const job = deploy.jobs.deploy;
  // Never a designated self-hosted runner (owner rule): GitHub-hosted, tunnelled to Helix.
  assert.equal(job['runs-on'], 'ubuntu-latest');
  const tunnel = step('Open the SSH tunnel to Helix\'s API server');
  assert.match(tunnel.run, /-L 127\.0\.0\.1:6443:192\.168\.0\.99:6443/);
  assert.match(tunnel.run, /StrictHostKeyChecking=yes/);
  assert.match(step('Write the production KUBECONFIG').run, /--server=https:\/\/127\.0\.0\.1:6443 --tls-server-name=192\.168\.0\.99/);
  assert.equal(job.environment, 'production');
  assert.equal(job.concurrency['cancel-in-progress'], false);
  const pin = step('Pin the helix overlay to the built image digest');
  assert.equal(pin['working-directory'], 'deploy/k8s/overlays/helix');
  assert.equal(pin.env.DIGEST, '${{ needs.build.outputs.digest }}');
  assert.match(pin.run, /kustomize edit set image "ghcr\.io\/gaulatti\/alana=\$\{IMAGE\}@\$\{DIGEST\}"/);
  assert.equal(step('Apply the helix overlay').run, 'kubectl apply -k deploy/k8s/overlays/helix');
  assert.equal(step('Wait for the rollout').run, 'kubectl -n alana rollout status deployment/alana --timeout=900s');
  assert.match(step('Write the production KUBECONFIG').run, /kubectl config use-context alana/);
  assert.equal(step('Close the tunnel and remove the KUBECONFIG and key').if, 'always()');
  // The live-session gate comes before anything changes the cluster.
  const names = job.steps.map(s => s.name);
  assert.ok(names.indexOf('Open the SSH tunnel to Helix\'s API server') < names.indexOf('Write the production KUBECONFIG'));
  assert.ok(names.indexOf('Write the production KUBECONFIG') < names.indexOf('Defer while Alana is live'));
  assert.ok(names.indexOf('Defer while Alana is live') < names.indexOf('Pin the helix overlay to the built image digest'));
  assert.ok(names.indexOf('Pin the helix overlay to the built image digest') < names.indexOf('Apply the helix overlay'));
  assert.ok(names.indexOf('Apply the helix overlay') < names.indexOf('Wait for the rollout'));
});

// Runs the real gate step against a fake kubectl that answers from the environment.
function gate({deployment = 'deployment.apps/alana', pods = 'alana-7c9 2026-12-22T10:00:00Z', answer = 'idle', getFails = false} = {}) {
  const directory = mkdtempSync(join(tmpdir(), 'alana-gate-'));
  try {
    const kubectl = join(directory, 'kubectl');
    writeFileSync(kubectl, `#!/bin/bash
echo "$*" >> "${directory}/calls"
case "$*" in
  *"get deployment alana"*) [ "$FAKE_GET_FAILS" = 1 ] && exit 1; printf '%s' "$FAKE_DEPLOYMENT" ;;
  *"get pods"*) printf '%s' "$FAKE_PODS" ;;
  *" exec -i "*) cat > "${directory}/stdin"; printf '%s\\n' "$FAKE_ANSWER" ;;
  *) exit 2 ;;
esac
`);
    chmodSync(kubectl, 0o755);
    const result = spawnSync('bash', ['-c', step('Defer while Alana is live').run], {
      cwd: root, encoding: 'utf8',
      env: {PATH: `${directory}:${process.env.PATH}`, FAKE_DEPLOYMENT: deployment, FAKE_PODS: pods, FAKE_ANSWER: answer, FAKE_GET_FAILS: getFails ? '1' : '0'},
    });
    const read = name => { try { return readFileSync(join(directory, name), 'utf8'); } catch { return ''; } };
    return {...result, calls: read('calls'), stdin: read('stdin')};
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
}

test('a live session defers the deploy with a clear message', () => {
  for (const answer of ['live:lifecycle', 'live:tape']) {
    const result = gate({answer});
    assert.equal(result.status, 1, answer);
    assert.match(result.stdout, new RegExp(`::error::deferred: Alana is live \\(${answer.slice(5)} session on alana-7c9\\); re-run after the broadcast`));
  }
});

test('an idle renderer lets the deploy through, asking the pod with the committed gate script', () => {
  const result = gate();
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /alana-7c9 is not on air/);
  assert.match(result.calls, /-n alana exec -i alana-7c9 -c alana -- python3 -/);
  assert.equal(result.stdin, readFileSync(join(root, 'deploy/k8s/live_gate.py'), 'utf8'));
});

test('an unreadable answer refuses the deploy', () => {
  for (const answer of ['', 'unknown:control-api', 'idle-ish']) {
    const result = gate({answer});
    assert.equal(result.status, 1, answer);
    assert.match(result.stdout, /::error::could not read whether alana-7c9 is on air/);
  }
  const unreadable = gate({getFails: true});
  assert.equal(unreadable.status, 1);
  assert.match(unreadable.stdout, /cannot read the alana Deployment; refusing to deploy/);
});

test('a first deploy, or no running container, has nothing on air', () => {
  const first = gate({deployment: ''});
  assert.equal(first.status, 0);
  assert.match(first.stdout, /no alana Deployment yet: first deploy/);
  assert.doesNotMatch(first.calls, /get pods/);
  for (const pods of ['', 'alana-7c9 ']) {
    const result = gate({pods, answer: 'live:lifecycle'});
    assert.equal(result.status, 0, JSON.stringify(pods));
    assert.match(result.stdout, /no running alana container: nothing is on air/);
    assert.doesNotMatch(result.calls, /exec/);
  }
});
