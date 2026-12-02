# Prepared QA app storage

Preparing an app retains a separate app copy, distinct from Xcode output and the installed simulator app. Hosts can opt into checked external storage using the private owner-only file `~/.config/agent-qa/storage.json`.

The settings contain exactly `version` (1), `private_root`, and `volume_uuid`. Obtain the latter two from the local `dev-archive-store check` output; do not commit their machine-local values. The guard must verify the encrypted volume and ownership.

Configured copies go under `Caches/agent-qa-builds/<project>/<unique-id>` below the checked private root. Missing media, invalid settings, identity mismatch and aliased cache directories stop before copy, signing or device operations. Configured hosts never fall back to internal storage. Unconfigured hosts retain their previous location.

This sidecar is independent of account profiles and their GUI request digest. Existing prepared pointers, installed apps, bindings and device selections remain unchanged. Existing copies are not automatically relocated or deleted; protect active or unproven task copies.

This is an admission check, not a guarantee that media remain connected throughout an operation. Other external build-output rules still apply.
