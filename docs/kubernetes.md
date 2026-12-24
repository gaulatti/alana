# Alana on Helix Kubernetes

alana#46 deploys Alana to the Helix cluster, namespace `alana`, as the RENDER role of the
pinned chain contract (Helix, v1):

| Role | Service | condell endpoint | Media in | Media out |
|---|---|---|---|---|
| RENDER | Alana (ns `alana`) | `http://192.168.0.99:31952` | `https://alcantara.gaulatti.com/program/modoitaliano.tv` (hardcoded, owner ruling 2026-12-22) | RTMP to Croccante ingest `192.168.0.99:31935` |

## Layout

`deploy/k8s/` is a kustomize base plus one overlay.

| File | What it holds |
|---|---|
| `base/deployment.yaml` | One replica, `Recreate` (a renderer is a single publisher). The common picture profile: 1920x1080 at 30 fps, 6000k. `/dev/shm` is a 2Gi memory `emptyDir`. The readiness probe is the image health check. Encoder, GPU and resources come from the overlay. |
| `base/externalsecret.yaml` | `alana-control-token` from `k8s/alana/control-token` and `croccante-control-token` from `k8s/croccante/control-token`, through the `aws-sm` ClusterSecretStore with `data[].remoteRef.key` (plain strings). |
| `base/pvc.yaml` | `alana-state` (20Gi, `local-path`) at `/var/lib/alana`: lifecycle state and recordings. `RECORDING_QUOTA_BYTES` is 15 GiB so a recording fails closed before the claim fills. |
| `base/service.yaml` | `alana-condell`, NodePort 31952, to the container port `condell` (50051, the gRPC listener alana#45 adds). Until an image serves it, nothing listens behind it. |
| `base/networkpolicy.yaml` | Ingress: the condell port from `192.168.0.0/16`. Egress: `192.168.0.99/32` on 31935 and 31951, the same Croccante traffic to namespace `croccante` after the NodePort DNAT, HTTPS 443, and DNS. |
| `overlays/helix/program.yaml` | The Helix program: `PROGRAM_ID=modoitaliano.tv`, `CHANNEL_BROWSER_URL`, `RTMP_OUTPUTS=rtmp://192.168.0.99:31935/ingest/modoitaliano.tv` and `CROCCANTE_CONTROL_URL=http://192.168.0.99:31951`. The encoder: NVENC on the RTX 4060 (see below). |
| `live_gate.py` | The deploy's on-air check, run inside the live container. |

The tokens are mounted as files at `/etc/alana/secrets/alana-control-token` and
`/etc/alana/secrets/croccante-control-token`, and `ALANA_CONTROL_TOKEN_FILE` and
`CROCCANTE_CONTROL_TOKEN_FILE` point there. Not `/run/secrets` as in `docker-compose.yml`: CRI-O
on Helix mounts its own empty `/run/secrets` (Fedora's containers `mounts.conf`), which hides
any volume mounted there. No secret value is in git.

The hardcoded source lives only in `overlays/helix/program.yaml`. When render orders carry
the source (alana#45), deleting `CHANNEL_BROWSER_URL` and `PROGRAM_ID` there is the switch.
Until then `RTMP_OUTPUTS` points at Croccante's ingest; a render order's target replaces it.

## NVENC on Helix

The overlay encodes on Helix's RTX 4060 (owner, 2026-12-22), to spare the CPU:

- `runtimeClassName: nvidia` and `nvidia.com/gpu: 1` (request and limit). The RuntimeClass
  and the NVIDIA device plugin are platform steps on the cluster.
- `GPU_TYPE=NVIDIA`: `startup.sh` encodes every RTMP output with `h264_nvenc`
  (`-preset p4 -tune ll`). The image needs no change: Debian bookworm's amd64 `ffmpeg` is built
  with `ffnvcodec` (Build-Depends `libffmpeg-nvenc-dev`) and loads the driver's
  `libnvidia-encode` at run time, which the NVIDIA runtime mounts for the `video` capability.
- `NVIDIA_DRIVER_CAPABILITIES=video,compute,utility`. `NVIDIA_VISIBLE_DEVICES` is left to the device plugin, which sets it to the GPU it assigned.
- `ALLOW_SOFTWARE_FALLBACK=0`: without a working GPU the encoder fails and restarts with
  backoff instead of falling back to `libx264` on the CPU.
- CPU request 1500m, limit 3; memory 4Gi (request and limit).

## Deploy

`.github/workflows/deploy.yml` runs on a push to `main`, or on a manual dispatch from `main`.
It doesn't wait on `Alana CI`, which is disabled (owner ruling 2026-12-21):

1. **Build & push** (`ubuntu-latest`): builds the CI-verified commit for `linux/amd64` and
   pushes `ghcr.io/gaulatti/alana:latest` and `:<sha>`. The job outputs the image digest.
2. **Deploy** (GitHub-hosted `ubuntu-latest`, environment `production`): opens an SSH tunnel
   to Helix's API server (`192.168.0.99:6443`) with the tunnel-only key `HELIX_TUNNEL_KEY`
   (secret) to `HELIX_TUNNEL_TARGET`, with the host key pinned in `HELIX_KNOWN_HOSTS` (both
   variables), writes the `KUBECONFIG` secret (context `alana`) pointed at the tunnel, checks whether Alana is on air, pins the helix overlay to the digest
   with `kustomize edit set image`, runs `kubectl apply -k deploy/k8s/overlays/helix`, and
   waits for `kubectl rollout status deployment/alana` (15 minutes).

### On-air deferral

Before anything changes, the deploy runs `deploy/k8s/live_gate.py` inside every running
`alana` container (`kubectl exec`, script on stdin). The script asks the pod's own control
API on `127.0.0.1:8080` with the pod's own token, so the token never leaves the pod.

| Answer | Meaning | Deploy |
|---|---|---|
| `idle` | Lifecycle requested and actual state both `stopped`, no tape | continues |
| `live:lifecycle` | Lifecycle not stopped (starting, running, degraded, failed, stopping) | fails: `deferred: Alana is live ...; re-run after the broadcast` |
| `live:tape` | A private tape runs | fails, deferred |
| `unknown:<reason>` or no answer | The control API, the token or `PROGRAM_ID` could not be read | fails, refuses to replace the pod |

A first deploy (no Deployment) and a pod with no running `alana` container go through:
nothing is on air. To replace a pod whose control API cannot answer, an operator scales
the Deployment to zero first.

## Owner steps

- Namespace `alana` (quota, LimitRange, default-deny plus `allow-dns`, ServiceAccount
  `deployer`, `KUBECONFIG` in `production`): done, per the platform update on alana#46.
- Secrets Manager value `k8s/alana/control-token`: open. Until it exists the ExternalSecret
  does not sync, the pod cannot mount its tokens, and the rollout does not finish.

## Known limits (v1)

- Croccante's ingest admits a publisher only with a `?key=<PAT>` (`condell:stream:publish`).
  The overlay's `RTMP_OUTPUTS` carries no key, because no key may be in git: the keyed target
  comes with a condell render order (alana#45).
- `CROCCANTE_CONTROL_URL` points at Croccante's condell NodePort, the only Croccante control
  endpoint the chain contract opens. The legacy lifecycle calls reach Croccante only if it
  serves them there.
- The on-air check reads the legacy lifecycle and tape. A condell render order (alana#45)
  is not checked yet.
- Recording still encodes in software (`libx264` at `RECORDING_X264_PRESET`) while a Start or
  a tape runs, and shares the 3-CPU limit.
- **The legacy lifecycle cannot Start on this runtime yet.** `control-server.py` qualifies only
  `libx264` (`QUALIFIED_ENCODERS`), so with `GPU_TYPE=NVIDIA` the live profile is unqualified
  (`GET .../live-profile` answers 404), no television filler can become ready, and lifecycle
  Start answers 409 `filler-not-ready`. A tape Start still runs, but sends no RTMP. On-air
  rendering on Helix therefore needs either the condell render order (alana#45) or a
  measured qualification of `h264_nvenc` in `control-server.py`; neither is part of this
  deploy.
- The image is pulled from GHCR without an image pull secret, so the `alana` package must be
  public.
