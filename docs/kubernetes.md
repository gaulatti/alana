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
| `base/deployment.yaml` | One replica, `Recreate` (a renderer is a single publisher). Software encode: `GPU_TYPE` empty, `libx264` `veryfast`, `ALLOW_SOFTWARE_FALLBACK=1`, 1920x1080 at 30 fps, 6000k. CPU request 3, limit 4, memory 4Gi. `/dev/shm` is a 2Gi memory `emptyDir`. The readiness probe is the image health check. |
| `base/externalsecret.yaml` | `alana-control-token` from `k8s/alana/control-token` and `croccante-control-token` from `k8s/croccante/control-token`, through the `aws-sm` ClusterSecretStore with `data[].remoteRef.key` (plain strings). |
| `base/pvc.yaml` | `alana-state` (20Gi, `local-path`) at `/var/lib/alana`: lifecycle state and recordings. `RECORDING_QUOTA_BYTES` is 15 GiB so a recording fails closed before the claim fills. |
| `base/service.yaml` | `alana-condell`, NodePort 31952, to the container port `condell` (50051, the gRPC listener alana#45 adds). Until an image serves it, nothing listens behind it. |
| `base/networkpolicy.yaml` | Ingress: the condell port from `192.168.0.0/16`. Egress: `192.168.0.99/32` on 31935 and 31951, the same Croccante traffic to namespace `croccante` after the NodePort DNAT, HTTPS 443, and DNS. |
| `overlays/helix/program.yaml` | The Helix program: `PROGRAM_ID=modoitaliano.tv`, `CHANNEL_BROWSER_URL`, `RTMP_OUTPUTS=rtmp://192.168.0.99:31935/ingest/modoitaliano.tv` and `CROCCANTE_CONTROL_URL=http://192.168.0.99:31951`. |
| `live_gate.py` | The deploy's on-air check, run inside the live container. |

The tokens are mounted as files at `/run/secrets/alana-control-token` and
`/run/secrets/croccante-control-token`, the paths `docker-compose.yml` uses. No secret value is
in git.

The hardcoded source lives only in `overlays/helix/program.yaml`. When render orders carry
the source (alana#45), deleting `CHANNEL_BROWSER_URL` and `PROGRAM_ID` there is the switch.
Until then `RTMP_OUTPUTS` points at Croccante's ingest; a render order's target replaces it.

## Deploy

`.github/workflows/deploy.yml` runs when `Alana CI` completes green for a push to `main`, or
on a manual dispatch from `main`:

1. **Build & push** (`ubuntu-latest`): builds the CI-verified commit for `linux/amd64` and
   pushes `ghcr.io/gaulatti/alana:latest` and `:<sha>`. The job outputs the image digest.
2. **Deploy** (`helix-deploy`, environment `production`): writes the `KUBECONFIG` secret
   (context `alana`), checks whether Alana is on air, pins the helix overlay to the digest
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
- The image is pulled from GHCR without an image pull secret, so the `alana` package must be
  public.
