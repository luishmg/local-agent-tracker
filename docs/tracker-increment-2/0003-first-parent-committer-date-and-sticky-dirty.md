# Window boundaries come from first-parent committer dates, and dirty is sticky

Commit history is only a *proxy* for what was actually checked out on this laptop, and three
measured properties of the config repos show where the proxy leaks. ai-skills has **5 merge
commits and a live side branch** (`readme-k8s-manifest-harness`), whose commits carry dates
from before they were ever the active harness. **Three ai-skills commits have author ≠
committer date** from rebase/amend, so two different "when" values disagree. And **pi-config's
working tree is dirty right now** — config edited, used for days, committed later.

Windows are therefore derived from `git log --first-parent <default-branch>` using the
**committer** date: merges collapse to the single point where work landed on this machine,
and rebased commits are dated when they actually arrived here rather than when they were
first written. Dirtiness is recorded as a **sticky** flag, UPSERTed on `(repo, commit)` — once
a window has been observed dirty it stays flagged, even though the windows table itself is
rebuilt wholesale on every Collector Run.

Reflog is the only true record of what was checked out and was rejected on availability: it
expires (~90 days by default) and does not exist retroactively, so it cannot cover the corpus
that already exists — which is the entire population this feature was built to explain.

## Consequences

- Dirtiness is **forward-only and unrecoverable**. For the 26,663 messages already stored,
  whether a repo was dirty at the time is unknowable; the flag can only ever be truthful
  about runs observed from now on. Absence of the flag on historical rows is not evidence of
  a clean tree.
- The wholesale rebuild must merge, not replace, the dirty column — a plain `DELETE` +
  `INSERT` silently erases every dirty observation ever made.
- Dirty detection must use `git --no-optional-locks status --porcelain`. Verified: it reports
  changes without rewriting `.git/index`, which is what lets it run under the systemd unit's
  `ProtectHome=read-only` sandbox.
