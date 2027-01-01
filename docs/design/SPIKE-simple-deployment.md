# SPIKE — The simple deployment: one store per organization on Kubernetes

**Status:** measured · **decisions pending (Sven)** · nothing here is built or scheduled · **Date:** 2027-01-01.
**Method:** a throwaway prototype on a local three-node Kubernetes, restic, a small S3 server, and a model that tries every order of events; it follows [SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md).

## Verdict

- **The simple version works and is enough to start with:** about 1,030 lines of prototype, 85 lines of YAML, nothing cluster-wide of its own.
- **No restart, kill, move or lost ConfigMap lost an acknowledged write:** of 153,731 audited, 1,402 are missing, all from two volumes destroyed on purpose.
- **The first draft had two holes, in create and in restore;** both are closed, and the tests that showed them were repeated.
- **Not tested, needed before production:** a replicated network disk, a dead server, a power loss, a real S3.

## How it works

- A StatefulSet with one volume per pod; any pod passes a request on to the right one.
- One ConfigMap per organization names the pod; the pods and a person write it, never Git.
- **Serve rule:** the directory is on the own volume **and** the ConfigMap names this pod.
- **Create and restore:** write the ConfigMap as "unfinished" and read it back, **hear from every volume that it has nothing**, make the directory, mark the ConfigMap as finished.
  A crash leaves the organization offline; repeat the command.
- **A lost ConfigMap takes its organization offline until a person runs `repair`**, which names the only pod that has the store or changes nothing.
- **Move:** close, copy, rename the own directory to "sent", let the receiver take over, change the ConfigMap, delete the sent directory once the named pod has the store.
- **Backup:** a second container uploads a copy of each changed store; it needs `store.backup()` `[planned — separate spike]`.

## Operation

| Task | What a person does |
|---|---|
| Look, repair | `status` shows stores, backups, silent volumes, and directories without a ConfigMap or with one that names another pod; then `repair` |
| Update, scale up | Change the image or raise `replicas` in Git; `move` brings existing organizations to a new pod |
| Scale down | `empty stores-2` **directly before** lowering `replicas` (a restarted pod takes new stores again), then delete its volume claim |
| Volume lost | Delete its claim and the pod, then `restore --all`: only the newest backup, only where no volume has anything; a damaged one is refused |
| A volume does not answer | Bring it back first: create, restore and repair are refused until then |

`empty` refuses when the other pods are full; the maximum is a setting, **120 stores per pod with 1 GiB**, to be measured again with real data.

## Measured

About 70 writes per second, 260 to 302 small stores, 3 pods, a busy shared machine; "wait" is the longest time one write took, retries included.

| Event | Result |
|---|---|
| Image update (4 runs) | wait 4.6 to 6.6 s |
| Create with 3 callers, late writes and kills (100 organizations), then all ConfigMaps lost | one directory each, nothing lost |
| Restore with a pod down and all ConfigMaps lost | refused; with the pod back, `repair` took 5 s, nothing lost |
| Volume lost, two people restore at once | 87 stores back in 50 s, each restored once; up to 42 s of writes lost |
| Volume and all ConfigMaps lost, restores with kills | all back after repeating the command; up to 51 s of writes lost |
| Kills during an update (wait 18 s), an emptying (5 s), a backup and 905 random moves | nothing lost, all 200 backups checked are whole |
| Move of 400 MB / 1.6 GB (first draft, not repeated) | closed for 4 to 6 s / 17 to 19 s |

- **Model**, up to 59 million states per complete run: never two directories, never an old copy; without the questions to all volumes it finds a second directory again.
- **Against the never merged first version:** an update waits 5 to 7 s instead of 1 to 2 s, and a move stops a store for 11 s per GB instead of 0.4 s plus blocked writes.
  A lost volume costs minutes of writes instead of 1 to 3 s, and a wrong `replicas` takes organizations offline instead of being refused.

## Risks

- **A volume reset to an old snapshot serves its old data without a warning;** restore stores, never whole volumes.
- **With a volume, the writes since the last backup are lost:** up to about two backup rounds.
- **The receiver's volume is lost in the middle of a move:** a person renames the "sent" directory back, or deletes it and restores the backup if that is newer.
- The application must repeat a request after 503 or 504, and a repeated write must not count twice.
- Not built: an alarm on failed and old backups, cleaning old backups, deleting an organization, limited access to the commands.

## Decisions for Sven

- **Take the simple version**, with a wait of 5 to 7 s per image update and a backup every 5 minutes: recommended, together with the alarm.
- **Lost ConfigMaps need a person, and nobody creates organizations while a volume is silent:** recommended.
