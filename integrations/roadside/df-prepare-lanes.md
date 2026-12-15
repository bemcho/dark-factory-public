# Opt in to `df-flow` check lanes and isolated walks

Add these optional top-level fields to the flow manifest:

```json
{
  "check_lane": "e",
  "isolated_walks": true
}
```

- `check_lane` accepts one lowercase ASCII letter (`a` through `z`). The lane must be discoverable
  by `pwq` in the flow controller's queue environment. `pwq` can create the
  default lane `a` on its first submission. Routed `check` submissions
  receive `--lane` and use the selected lane's target. Integration `build`,
  `test` and `gate` use the controller's usual queue home and warm cache,
  including any `ROADSIDE_QUEUE_TARGET` override. Keep that target outside
  any separate check lane's home. Poll by job ID with `pwq status ID`.
- `isolated_walks` accepts `true` or `false`. Setting it to `true` passes
  `DF_ISOLATED_WALKS=1` on `verify` submissions. Use a `pwq` version that
  supports isolated walks. The field defaults to `false`.

On a small drive, omit both fields or provision only the extra check lanes
you plan to use. Each lane needs space for its own snapshot and build output.

Create the extra homes explicitly before enabling `check_lane`. To reserve
lanes `b` through `e` from the factory root, run:

```sh
integrations/roadside/df-prepare-lanes --checks-only b c d e
queue/pwq list --lane e
```

The helper accepts lane letters `b` through `z`. It creates homes such as
`roadside-queue-e` alongside `ROADSIDE_QUEUE_HOME`
(default `~/.local/state/roadside-queue`). Use the same environment as
the flow controller. The command creates lane homes with mode `700` and
lock files with mode `600`. Preparation and manifest validation both
require a home and locks private to the queue user and reject symlinks at
the lane's lock, cache, snapshot and target paths. Both preserve existing
permissions and lock files.

`--checks-only` creates a private `.pwq-checks-only` marker in each requested
home, including homes that already exist. Repeating the command preserves
the existing marker. Automatic `parallel_builds` spillover onto marked
homes requires a managed check with matching warm history. Explicit
`--lane` submissions, the configured `ROADSIDE_QUEUE_HOME`,
existing job receipts and monitor discovery still use those homes. Running
the helper without `--checks-only` only prepares the home and locks. An
unmarked home remains eligible for normal automatic spillover.

### Unreserve a lane

As the queue user, confirm the exact private lane home under the controller's
canonical queue parent. Remove only its `.pwq-checks-only` file, keeping the
home, lock files and job directories in place. For lane `e` at the default
location, take the queue's decision lock while removing the marker:

```sh
queue_parent="$HOME/.local/state"
flock --exclusive "$queue_parent" rm -- "$queue_parent/roadside-queue-e/.pwq-checks-only"
```

Future submissions can spill over to `e` once it is idle and meets the
normal admission requirements. Existing jobs keep their assigned lanes.

### Existing home permissions

If an existing home has mode `775` and its locks already have mode `600`,
the owner should tighten the home to `700` before opting in. For lane `b`
at its default location, the owner can use this command.

```sh
chmod 700 "$HOME/.local/state/roadside-queue-b"
```
