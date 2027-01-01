# SPIKE — The simple deployment: one store per organization on Kubernetes

**Status:** measured, verdict below · **decisions pending (Sven)** · nothing here is built or scheduled.
**Date:** 2027-01-01.
**Method:** a throwaway prototype on a local three-node Kubernetes 1.36 with Argo CD 3.6.7, restic 0.20.0 and a small S3 server; up to 160 writes per second during the tests; every acknowledged write audited at the end.
It follows [SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md) and simplifies a first version that was never merged (own resource types, Litestream, automatic emptying).

## Verdict

- **The simple version works and is enough to start with:** 874 instead of 1,924 lines of prototype, 86 instead of 247 lines of YAML, nothing cluster-wide of its own.
- **No restart, kill or move lost an acknowledged write**, out of 877,488 audited; the 19,825 missing ones belong to the three tests that destroyed disks on purpose.
- **The price:** 2 to 5 s of waiting per image update, 11 s of pause per GB when a store moves, and minutes instead of about one second of lost writes when a replicated disk is lost as a whole.
- **Not tested:** a replicated network disk, a dead server, a real S3.

## How it works

- A StatefulSet with one volume per pod; any pod forwards a request to the right one.
- One ConfigMap per organization, `org-<name>`, names the pod; the pods write it, it is never in Git.
- **Serve rule:** the directory is on the own volume **and** the ConfigMap names this pod.
- **Create** is an explicit call, refused if the organization exists or S3 has a backup of it.
- **A lost ConfigMap** is written again by the pod that has the directory.
- **Move**, only by the commands `move` and `empty`:
  1. Close the store and send it to `<org>.part-<sender>` on the other pod; a failure here changes nothing.
  2. Rename the own directory to `<org>.sent-<receiver>`; from here it only goes forward, also after a crash.
  3. The receiver renames its copy to `<org>`, the ConfigMap is changed, the sent directory is deleted.
- A volume refuses a store while it still has a `sent` directory of it.
- After a start, a pod opens its stores one after another.
- `durability="commit"` syncs every write to disk before it is acknowledged.

## Operation

| Task | What a person does |
|---|---|
| Scale up | Raise `replicas` in Git; new organizations go to the emptiest pod, `move` brings existing ones |
| Update | Change the image in Git; each pod restarts on its own volume |
| Scale down | First `empty stores-2` until it answers `left: {}`, then lower `replicas` in Git |
| Volume lost | `restore --all`: only the newest backup, only where no volume has the store |
| Everything lost | Argo CD, namespace with secret, application, `restore --all`; Git, S3 and the restic password must be outside the cluster |
| Newest backup damaged | The restore refuses; a person picks an older one with `restic restore <id>` and a rename |

**Backup:** a second container in the pod asks for `store.backup(directory)`, uploads it with restic, one repository per organization, and skips unchanged stores.
`store.backup()` does not exist in datacrystal yet `[planned — separate spike]`.

## Measured

"Wait" is the longest time one write of a user took, retries included; load is the one-minute average of the shared 8-core machine.

| Event | Longest wait | Load |
|---|---|---|
| Image update, 2 pods, 40 stores (7 runs) | 2.0 to 3.8 s | 5 to 6 |
| Image update, 2 pods, 200 stores (3 runs) | 4.6 to 4.9 s | 7 to 8 |
| Image update, 3 pods, 210 stores (2 runs) | 4.1 and 4.2 s | 6 to 7 |
| The same on a very busy machine (4 runs) | 6, 13, 23 and 27 s | 31 to 57 |
| Program killed, 40 / 200 stores, opened one after another | 1.6 to 2.3 s / 2.7 to 3.7 s | 4 to 8 |
| The same, all stores opened at once | 6 to 16 s / 13 to 24 s | 4 to 8 |
| Scale up from 2 to 3 | 0.1 s | 6 |
| Empty a pod with 70 small stores, took 3.8 s; then scale down | 0.1 s | 6 |
| Move a store of 400 MB / 1.6 GB | closed for 4 to 6 s / 17 to 19 s | 6 |
| All 211 ConfigMaps deleted at once | 0.6 s | 17 |
| S3 away for 90 s (no organization can be created meanwhile) | 0.14 s | 9 |

- **Opening one after another fixes the long first write after a kill**; after a planned restart it makes no difference.
- **Random test of the move:** 4,609 moves, 18 kills, 40 % of the ConfigMap writes late or without an answer, nothing lost.
  It found a hole in my first draft, which the sender's name and the refusal of a `sent` directory close.
- **Model of the move:** one store, three pods, up to 3.5 million states, never a second or an old copy; creating and restoring are not in it.
- **Scaled down without emptying:** those organizations get `503 stores-2 is not reachable`, **while Argo CD shows `Synced` and `Healthy`**.
  Raising the number again brought them back in 5 s, nothing lost.
- **Volume lost:** the pod answers 503, never an empty store; 61 stores were back in 19 and 40 s.
  Lost with a backup every 60 s: median 23 s of writes, at most 52 s.
  Before I let the oldest backup go first, two stores had lost 27 minutes.
- **Everything lost:** 210 of 212 organizations back after 3 minutes (load 20), two by hand because I had damaged their newest backup.
  Lost without these two: median 36 s, at most 262 s, because S3 had been away shortly before.
- **Backup cost:** 0.75 s of about one CPU core per **changed** store, up to 2 s on a busy machine, so about 400 changed stores per pod in 5 minutes (calculated).
- **Memory:** 350 MiB for 101 small stores, but 951 MiB for 139 after a kill; with a limit of 640 MiB a pod with 117 stores was killed for it.

## Compared with the first version

The two were measured on different days with different stores and load, so compare roughly.

| | First version | Simple version |
|---|---|---|
| Image update, 200 stores | 1.1 to 1.8 s | 4.6 to 4.9 s |
| Move of about 2 GB | 0.4 s, then writes blocked 17 to 20 s | 17 to 19 s for 1.6 GB |
| Lost with a volume | 1 to 3 s | the backup interval plus one backup run |
| Restore of all, about 210 stores | 12 to 27 s | 127 s |
| Scale down too early | refused by the API server | accepted, organizations offline |
| Lost directory object | sometimes a person | repairs itself |

**What was removed, and the risk that returns** (reasoned, except the waits, the pause and the early scale-down):

| Removed | Risk |
|---|---|
| Moving stores away at an update | Seconds of waiting, probably more when a network disk changes its node |
| Litestream | Minutes of writes when the replicated disk is lost as a whole |
| Gate in the API server, automatic emptying | A wrong number in Git takes organizations offline until it is corrected |
| Epochs and copy numbers | **If a volume is reset to an old snapshot, its old data is served without a warning**; restore stores, never whole volumes |
| Own resource type | No check of a wrong edit; the pods may change every ConfigMap, so they need a namespace of their own |
| Asking all pods before creating | ConfigMap lost, pod down and no backup yet, all at once: a second, empty store can be created |
| Sending ahead while the store is open | 11 s of pause per GB |
| Watching the pods | The cluster's DNS must not cache pod names for long (30 s is a common setting; here it was off) |
| Automatic balancing | A new pod helps existing organizations only after `move` |

## Known limits

- A ConfigMap deleted twice plus one very late write can name the wrong pod; the store is offline until a person deletes that ConfigMap.
- The application must repeat a request after 503 or 504, and a repeated write must not count twice.
- **An alarm on the age of the oldest backup is needed:** one damaged file in a repository stopped the backups of that store.
- A broken backup container makes its pod "not ready", and the next update then waits.
- **Cleaning old backups is not finished:** one run over 212 repositories did not end in 9 minutes, and locks of killed uploads stopped it for some.
- Not covered: deleting an organization, limited access to the commands.

## Decisions for Sven

| Decision | Recommended |
|---|---|
| Take the simple version | yes |
| Accept about 5 s of waiting per image update | yes, if the application repeats requests |
| Back up every 5 minutes | yes, with the alarm |
| Test a replicated disk on the real cluster: pod changes its node, dead server, power loss | yes, before production |
