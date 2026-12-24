import assert from 'node:assert/strict';
import {execFileSync, spawnSync} from 'node:child_process';
import {mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {parse, parseAllDocuments} from 'yaml';

// Static contract of deploy/k8s (alana#46-1) against the pinned chain contract (Helix, v1).
// It reads the committed manifests and opens no cluster connection.
const root = fileURLToPath(new URL('../../', import.meta.url));
const base = join(root, 'deploy/k8s/base');
const helix = join(root, 'deploy/k8s/overlays/helix');
const SOURCE = 'https://alcantara.gaulatti.com/program/modoitaliano.tv';
const PROGRAM = 'modoitaliano.tv';
const LAN_NODE = '192.168.0.99/32';

const documents = file => parseAllDocuments(readFileSync(file, 'utf8')).map(document => document.toJS());
const baseKustomization = parse(readFileSync(join(base, 'kustomization.yaml'), 'utf8'));
const helixKustomization = parse(readFileSync(join(helix, 'kustomization.yaml'), 'utf8'));
const objects = baseKustomization.resources.flatMap(resource => documents(join(base, resource)));
const find = (kind, name) => {
  const found = objects.filter(object => object.kind === kind && object.metadata.name === name);
  assert.equal(found.length, 1, `${kind}/${name}`);
  return found[0];
};
const deployment = find('Deployment', 'alana');
const container = deployment.spec.template.spec.containers.find(c => c.name === 'alana');
const patch = documents(join(helix, 'program.yaml'))[0];
const patchEnv = patch.spec.template.spec.containers.find(c => c.name === 'alana').env;
const env = list => Object.fromEntries(list.map(entry => [entry.name, entry.value]));
// The env the pod gets: the overlay's strategic merge on the base, by name.
const effectiveEnv = {...env(container.env), ...env(patchEnv)};

test('kustomize lists every base manifest, and the helix overlay builds on the base in namespace alana', () => {
  const files = readdirSync(base).filter(name => name.endsWith('.yaml') && name !== 'kustomization.yaml').sort();
  assert.deepEqual([...baseKustomization.resources].sort(), files);
  assert.equal(baseKustomization.namespace, 'alana');
  assert.equal(helixKustomization.namespace, 'alana');
  assert.deepEqual(helixKustomization.resources, ['../../base']);
  assert.deepEqual(helixKustomization.patches, [{path: 'program.yaml'}]);
  assert.deepEqual(helixKustomization.images, [{name: 'ghcr.io/gaulatti/alana', newName: 'ghcr.io/gaulatti/alana', newTag: 'latest'}]);
  assert.equal(container.image, 'ghcr.io/gaulatti/alana:latest');
});

test('the hardcoded source and program live only in the helix overlay', () => {
  assert.equal(effectiveEnv.CHANNEL_BROWSER_URL, SOURCE);
  assert.equal(effectiveEnv.PROGRAM_ID, PROGRAM);
  assert.equal(env(container.env).CHANNEL_BROWSER_URL, undefined);
  assert.equal(env(container.env).PROGRAM_ID, undefined);
  // Config, not code: no tracked file but the overlay carries the URL (docs and tests may name it).
  const tracked = execFileSync('git', ['ls-files', '--cached', '--others', '--exclude-standard'], {cwd: root, encoding: 'utf8'}).split('\n').filter(Boolean);
  const carriers = tracked.filter(path =>
    !path.endsWith('.md') && !path.startsWith('test/') && !path.startsWith('.github/tests/') &&
    readFileSync(join(root, path), 'utf8').includes(SOURCE));
  assert.deepEqual(carriers, ['deploy/k8s/overlays/helix/program.yaml']);
});

test('one Recreate replica with the pinned CPU, memory, GPU and /dev/shm', () => {
  assert.equal(deployment.spec.replicas, 1);
  assert.deepEqual(deployment.spec.strategy, {type: 'Recreate'});
  // The base leaves resources to the overlay; the overlay sets them whole.
  assert.equal(container.resources, undefined);
  const resources = patch.spec.template.spec.containers.find(c => c.name === 'alana').resources;
  assert.deepEqual(resources, {
    requests: {cpu: '1500m', memory: '4Gi', 'nvidia.com/gpu': 1},
    limits: {cpu: '3', memory: '4Gi', 'nvidia.com/gpu': 1},
  });
  assert.equal(patch.spec.template.spec.runtimeClassName, 'nvidia');
  assert.equal(deployment.spec.template.spec.runtimeClassName, undefined);
  const volumes = Object.fromEntries(deployment.spec.template.spec.volumes.map(volume => [volume.name, volume]));
  const mounts = Object.fromEntries(container.volumeMounts.map(mount => [mount.mountPath, mount.name]));
  assert.deepEqual(volumes[mounts['/dev/shm']].emptyDir, {medium: 'Memory', sizeLimit: '2Gi'});
  assert.equal(volumes[mounts['/var/lib/alana']].persistentVolumeClaim.claimName, 'alana-state');
  find('PersistentVolumeClaim', 'alana-state');
  assert.deepEqual(deployment.spec.selector.matchLabels, {app: 'alana'});
  assert.deepEqual(deployment.spec.template.metadata.labels, {app: 'alana'});
});

test('Helix encodes with NVENC at 1080p30 and 6000k, and a missing GPU never falls back to the CPU', () => {
  for (const [name, value] of Object.entries({
    GPU_TYPE: 'NVIDIA', ALLOW_SOFTWARE_FALLBACK: '0',
    NVIDIA_DRIVER_CAPABILITIES: 'video,compute,utility', RESOLUTION: '1920x1080', FPS: '30',
    VIDEO_BITRATE: '6000k', LIVEKIT_ENABLED: '0',
  })) assert.equal(effectiveEnv[name], value, name);
  // The device plugin assigns the GPU; NVIDIA_VISIBLE_DEVICES=all would bypass that.
  assert.equal(effectiveEnv.NVIDIA_VISIBLE_DEVICES, undefined);
  // The encoder choice is the overlay's alone.
  for (const name of ['GPU_TYPE', 'ALLOW_SOFTWARE_FALLBACK', 'VIDEO_ENCODER']) assert.equal(env(container.env)[name], undefined, name);
  // startup.sh maps GPU_TYPE=NVIDIA to h264_nvenc for every RTMP output.
  const startup = readFileSync(join(root, 'startup.sh'), 'utf8');
  assert.match(startup, /case "\$\{GPU_TYPE:-\}" in NVIDIA\) rtmp_encoder=h264_nvenc/);
  assert.match(startup, /h264_nvenc\) VIDEO_ARGS=\(-c:v h264_nvenc /);
});

test('outputs go to the Croccante ingest NodePort', () => {
  assert.equal(effectiveEnv.RTMP_OUTPUTS, `rtmp://192.168.0.99:31935/ingest/${PROGRAM}`);
  assert.equal(effectiveEnv.CROCCANTE_CONTROL_URL, 'http://192.168.0.99:31951');
});

test('the condell Service is NodePort 31952 on the container condell port', () => {
  const service = find('Service', 'alana-condell');
  assert.equal(service.spec.type, 'NodePort');
  assert.deepEqual(service.spec.selector, {app: 'alana'});
  assert.equal(service.spec.ports.length, 1);
  const [port] = service.spec.ports;
  assert.equal(port.nodePort, 31952);
  assert.equal(port.targetPort, 'condell');
  assert.equal(container.ports.find(p => p.name === 'condell').containerPort, port.port);
  // Only the condell port is exposed off the pod.
  assert.equal(objects.filter(object => object.kind === 'Service').length, 1);
});

test('both tokens come from aws-sm and mount at the docker-compose.yml paths', () => {
  const compose = parse(readFileSync(join(root, 'docker-compose.yml'), 'utf8'), {merge: true});
  const composeEnv = compose['x-alana-env'];
  const keys = {};
  for (const name of ['alana-control-token', 'croccante-control-token']) {
    const external = find('ExternalSecret', name);
    assert.deepEqual(external.spec.secretStoreRef, {kind: 'ClusterSecretStore', name: 'aws-sm'});
    assert.equal(external.spec.target.name, name);
    assert.equal(external.spec.dataFrom, undefined);
    assert.equal(external.spec.data.length, 1);
    keys[name] = external.spec.data[0].remoteRef.key;
    assert.equal(external.spec.data[0].secretKey, 'token');
  }
  assert.deepEqual(keys, {'alana-control-token': 'k8s/alana/control-token', 'croccante-control-token': 'k8s/croccante/control-token'});

  const tokens = deployment.spec.template.spec.volumes.find(volume => volume.name === 'tokens');
  const mount = container.volumeMounts.find(m => m.name === 'tokens');
  assert.equal(mount.readOnly, true);
  const files = tokens.projected.sources.map(source =>
    [`${mount.mountPath}/${source.secret.items[0].path}`, source.secret.name, source.secret.items[0].key]);
  assert.deepEqual(files, [
    [effectiveEnv.ALANA_CONTROL_TOKEN_FILE, 'alana-control-token', 'token'],
    [effectiveEnv.CROCCANTE_CONTROL_TOKEN_FILE, 'croccante-control-token', 'token'],
  ]);
  // CRI-O on Helix mounts its own empty /run/secrets over anything mounted there.
  assert.equal(effectiveEnv.ALANA_CONTROL_TOKEN_FILE, '/etc/alana/secrets/alana-control-token');
  assert.equal(effectiveEnv.CROCCANTE_CONTROL_TOKEN_FILE, '/etc/alana/secrets/croccante-control-token');
  assert.ok(!mount.mountPath.startsWith('/run/secrets'));
});

test('the NetworkPolicy opens the chain ports and the condell ingress, nothing else in', () => {
  const policy = find('NetworkPolicy', 'alana-renderer');
  assert.deepEqual(policy.spec.podSelector, {matchLabels: {app: 'alana'}});
  assert.deepEqual(policy.spec.policyTypes, ['Ingress', 'Egress']);
  const condell = container.ports.find(p => p.name === 'condell').containerPort;
  assert.deepEqual(policy.spec.ingress, [{from: [{ipBlock: {cidr: '192.168.0.0/16'}}], ports: [{protocol: 'TCP', port: condell}]}]);
  const node = policy.spec.egress.find(rule => rule.to?.[0]?.ipBlock?.cidr === LAN_NODE);
  assert.deepEqual(node.ports, [{protocol: 'TCP', port: 31935}, {protocol: 'TCP', port: 31951}]);
  const https = policy.spec.egress.find(rule => rule.to?.[0]?.ipBlock?.cidr === '0.0.0.0/0');
  assert.deepEqual(https.ports, [{protocol: 'TCP', port: 443}]);
  const dns = policy.spec.egress.find(rule => rule.ports?.some(port => port.port === 53));
  assert.deepEqual(dns.ports, [{protocol: 'UDP', port: 53}, {protocol: 'TCP', port: 53}]);
  // After kube-proxy's DNAT the same Croccante traffic targets the Croccante pods.
  assert.ok(policy.spec.egress.some(rule =>
    rule.to?.[0]?.namespaceSelector?.matchLabels?.['kubernetes.io/metadata.name'] === 'croccante'));
  // No rule opens all egress.
  assert.ok(policy.spec.egress.every(rule => Object.keys(rule).length > 0 && rule.to?.length));
});

test('the effective pod env passes the image config validation', () => {
  const directory = mkdtempSync(join(tmpdir(), 'alana-k8s-'));
  try {
    writeFileSync(join(directory, 'alana'), 'test-token\n');
    writeFileSync(join(directory, 'croccante'), 'test-token\n');
    const result = spawnSync('bash', [join(root, 'validate-config.sh')], {
      encoding: 'utf8',
      env: {
        PATH: process.env.PATH, ...effectiveEnv, ALANA_VALIDATE_ONLY: '1',
        ALANA_CONTROL_TOKEN_FILE: join(directory, 'alana'), CROCCANTE_CONTROL_TOKEN_FILE: join(directory, 'croccante'),
      },
    });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /\[config\] valid/);
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('every env name the pod sets is one the image or the NVIDIA runtime reads', () => {
  const sources = ['startup.sh', 'validate-config.sh', 'control-server.py', 'recording.py']
    .map(file => readFileSync(join(root, file), 'utf8')).join('\n');
  // NVIDIA_* are read by the NVIDIA container runtime, not by the image.
  for (const name of Object.keys(effectiveEnv).filter(name => !name.startsWith('NVIDIA_'))) assert.ok(sources.includes(name), name);
});
