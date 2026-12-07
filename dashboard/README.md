# Connectome import dashboard

A self-updating status board for every connectome VFB imports. It answers, at a
glance: **what stage is each import at, which version, is it live in the current
release, and does it need updating** — without anyone maintaining a board by hand.

**[Open the live dashboard →](https://virtualflybrain.github.io/VFB_connectomics_import/)**
(colour-coded HTML; an emoji `STATUS.md` is published alongside it).

Generated output is **never committed** — it is built into `site/` and published to
GitHub Pages by the [`Connectome dashboard`](../.github/workflows/dashboard.yml)
workflow: nightly at 05:30 UTC, on push to main, and on demand from the workflow's
**Run workflow** button. Nothing regenerating lives in git, so it can never cause a
merge conflict.

**When something breaks.** If any check could not run (an endpoint down, a query
rejected, a secret missing) the page still publishes, with a "N check(s) could not
run" link, and then the run fails, so it shows red in Actions. GitHub emails a failed
*scheduled* run to whoever last edited the `cron:` line in the workflow. If the
nightly run stops altogether, the page shows a red banner once it is more than 36
hours old.

## How it reads

Rows are connectomes, columns are stages. Each cell has two parts:

| Part | Meaning |
|---|---|
| **Fill colour** | the work state |
| **Live dot** | whether it is actually live in the current release (checked in PDB) |

Fill: 🟩 done for the current release · 🟧 needs update · 🟥 in progress ·
⬜ not started · 🔳 unknown (a probe couldn't tell) · ➖ not applicable (won't be
done for this connectome, e.g. no NT predictions exist for it).
Dot: 🔵 / ● live now · ⚪ / ○ done but **not live yet**.

So 🟩● = live; 🟩○ = done (built, or curated in the KB) but not yet in the running
release; 🟧 = built from an older release than the current Site, or (Dataset record
only) a newer version exists upstream with no Site yet.

## The one file you edit: `connectomes.yaml`

Everything volatile (done? live? needs update?) is **derived by probes at build
time — never typed by a human**, because manual status always goes stale. The
manifest holds only stable identity facts plus, per stage-cell, *how to check it*.

Each cell can define up to three probes:

```yaml
dataset:
  fill:   {type: kb_dataset}                           # colour
  update: {type: neuprint_upstream}                    # -> orange if newer upstream
  live:   {type: pdb_cypher}                           # -> the dot
```

Only the **Dataset record** cell has an `update:` probe. Every other cell is
measured against the current Site, not the source (see below).

### Probe types

| Type | Checks | Notes |
|---|---|---|
| `owl_file` | which release a built OWL is from, against the current one | reads the header of a repo file (`path:`), a remote file (`url:`) or the newest data-server match (`match:`). See below. Used for n→n and n→r |
| `images` | share of the Site's neurons with a registered skeleton or mesh, and a HEAD request for the files of a random sample of 10 of those neurons on the data server (a neuron passes if any of its registered files is served: male-CNS neurons are registered to both templates but many have files for only one; see IMG-2 in [`docs/ISSUES.md`](../docs/ISSUES.md)) | **Skeletons / Meshes**. Done at ≥ 99% imaged with every sampled neuron served (`min_fraction`, `sample`) |
| `rois` | individuals in the connectome's ROI DataSet (`roi_dataset`, e.g. `Berg2025aroi`) | **ROIs loaded** |
| `typing` | share of the Site's neurons with an FBbt type other than neuron / adult neuron / larval neuron (the connectome-curation records) | **FBbt annotations**. Done at ≥ 90% (`min_fraction`) |
| `nblast` | share of the Site's neurons with a registered skeleton (`swc`) that have at least one `has_similar_morphology_to` edge | **NBLAST scores**. Done at ≥ 99% (`min_fraction`). Queries **PDB** by default: the scores are made by [VFB_similarity_import](https://github.com/VirtualFlyBrain/VFB_similarity_import) on Jenkins and added to PDB by the release's polishing step, so they never pass through the KB. Says whether each neuron has *been* scored, not whether the score is from its current skeleton (a rerun after an SWC change doesn't show) |
| `nt_release` | which Site the published NT predictions were built from: the release loads `VFB_NT.owl.gz` from the latest GitHub release of [vfb-neurotransmitter-predictions](https://github.com/VirtualFlyBrain/vfb-neurotransmitter-predictions) (vfb-k8s `nt-publish`), and the OWL doesn't record its sources, so this reads `VFB_NT.Makefile` at that release's tag | **NT predictions** colour. Current Site named → done; only an earlier Site (`term_replaced_by` chain) → needs update; neither → not started. Uses `GITHUB_TOKEN` when set, to avoid the anonymous rate limit |
| `nt_predictions` | share of the Site's neurons with a predicted neurotransmitter in **PDB**: a `capable_of` edge to a GO NT-secretion class that carries a `confidence_value` | **NT predictions** live dot. Done when any neuron has one (`min_fraction`, default 0): neurons under 100 presynapses, and BANC predictions that conflict with a verified NT, are left out by design, so the share is in the tooltip rather than a threshold |
| `not_applicable` | nothing: the stage won't be done for this connectome | ➖ with the `reason:` as tooltip. FANC and CATMAID NT predictions; FANC's retired cell (first release) |
| `retired` | every earlier Site (`term_replaced_by` → current): its neurons that are not on the current Site (DataSet nodes excluded) are all `Deprecated`; and, for neuPrint Sites, the Site is `Deprecated` exactly when neuPrint no longer serves that dataset version. Follows the VFB2 page *Versions & Deprecation*: old Sites whose links still resolve stay live | **Old version retired**. Done when there is no earlier Site. The neuPrint Site check needs `NEUPRINT_TOKEN` and is skipped without it |
| `neuprint_upstream` | is a newer version available upstream | *update* probe; needs `NEUPRINT_TOKEN` env |
| `gcs_versions` | newer version folder in a public GCS bucket | *update* probe; tokenless (BANC, FANC) |
| `codex_version` | the version [FlyWire Codex](https://codex.flywire.ai/) serves for `dataset:` (e.g. `FAFB`), read from the dataset tiles on its public home page | *update* probe (FlyWire). Codex's API needs a Google sign-in and the page shows only the served version, not a list |
| `pdb_cypher` | is it live in PDB right now | *live* probe (and the *fill* probe for CATMAID n→n, which each release builds from the live server). Uses a stage-aware default query, or a `query:` you supply |
| `kb_dataset` | does this version's `Site` exist in the **KB**, flagged `is_data_source`, with one `DataSet` the source of all its neurons? | *fill* probe for the **Dataset record** column (all rows). See below. Needs `KB_USER`/`KB_PASSWORD` |
| `pdb_dataset` | the same check against **PDB** | not used at present: the record is curated in the KB, and the `live:` dot covers PDB |
| `kb_cypher` | is it curated in the KB right now | *fill* probe for cells where "done" ≠ "live", e.g. neurons loaded but not yet released |
| `owl_index`, `repo_glob`, `jenkins` | file on the data server / in the repo; Jenkins job state | not used at present |
| `manual` | a fixed `state:` | last resort — **will drift**, avoid |

`images`, `rois`, `typing` and `retired` query the KB by default
(`store: kb`; `store: pdb` to change). Used as a cell's `live:` probe they run the
same check against PDB. If the KB can't be queried they fall back to PDB, with a note
(and the run counts it as a check that could not run).

Any probe that can't reach its endpoint degrades to 🔳 unknown; it never breaks
generation. A cell with **no probe wired** is also 🔳 unknown — never ⬜, because
"we never checked" is a different claim from "this work has not begun".

## The current Site: followed, not typed

Each connectome's `vfb_site` / `kb_site` in the manifest is an **anchor**. At build
time the generator follows `term_replaced_by` from it to the end of the chain (KB
first, then PDB), uses that as the target Site, finds PDB's spelling of it, and takes
`version` from its label (`...MANC:v1.2.3` → `1.2.3`). A new release therefore needs no
manifest edit: when MANC moved from 1.2.1 to 1.2.3 the dashboard followed it, and its
n→n and n→r files, still built from 1.2.1, turned orange. The Version cell's tooltip
says which Site is current and whether the manifest's is superseded.

When the chain moves past the manifest's Site, `vfb_dataset` / `kb_dataset` are
ignored, because they name the older release. Set `pin_site: true` on a connectome to
switch the resolution off.

### The `dataset` column

`kb_dataset` checks the current Site in the KB. VFB versioning moves the
`Connectome` label and `is_data_source` flag onto each new release's Site, and a
connectome Site has no direct edge to its `DataSet`: the link is through the
neurons (`database_cross_reference` → Site, `has_source` → DataSet). So:

| Result | State |
|---|---|
| no `Site` with that `short_form` | ⬜ not started |
| `Site` exists but `is_data_source` unset | 🟥 in progress — record built, not yet the current source |
| no one `DataSet` is the `has_source` of every non-deprecated neuron on the Site, or some neurons have none | 🟥 in progress |
| the manifest names a `DataSet` (`kb_dataset` / `vfb_dataset`) and it isn't that covering one | 🟥 in progress |
| otherwise | 🟩 done; the tooltip names the DataSet, and any others the neurons also carry |

DataSet and pub nodes cross-referenced to the Site (CATMAID) are not counted as
neurons. A Site with no neurons yet is judged on the Site, plus the named
DataSet's existence. CATMAID Sites have one DataSet per paper: give them
`single_dataset: false`, which only asks that every neuron has some DataSet.
Note PDB returns `is_data_source` as a single-element **list** (`[True]`), which
the probe normalises.

**A newer version upstream.** Only the dataset cell checks the source. When the
source has a version newer than the current Site, it alone turns 🟧, with "no Site
for it in the KB yet"; the rest of the row is unaffected, since nothing can be
built for a version VFB has no Site for. Once the new Site is created in the KB
and linked by `term_replaced_by`, the chain follows it: the dataset cell reports
on the new Site, and every other cell is measured against it. Work done for the
old Site but not yet for the new one turns 🟧: for the built files (n→n, n→r) from
the Site their header records; for the per-Site probes (neurons loaded, `images`,
`typing`, `nblast`) by rerunning the same check on the previous
Site (one `term_replaced_by` step back) whenever the new Site's result is ⬜ or 🟥,
and turning 🟧 if it was 🟩 there. The tooltip gives both results. ROIs loaded
reads a fixed `roi_dataset`, so it does not change with the Site. FlyWire is checked
against the version Codex serves; CATMAID has no upstream check (it is built from
the live server). NT predictions turn 🟧 when the latest release was built from an
earlier Site (`nt_release`). The tooltip always gives the upstream result, including
"skipped" when the check couldn't run.

**Why the KB, not PDB.**
Creating the `Site`/`DataSet` nodes is a *curation* step that happens in the KB;
PDB only catches up at the next release. Probing PDB for a target version that has
been built but not released returns ⬜ not started — i.e. claims nobody began work
that is in fact finished and waiting. The `live:` dot is what reports whether it
reached PDB. The same argument applies to **Neurons loaded** (`kb_cypher`).

The two stores **do not spell `short_form`s identically** — the KB keeps the
neuPrint hyphen (`male-cns_v1_0`), PDB underscores it (`male_cns_v1_0`). Give
`kb_site` / `kb_dataset` alongside `vfb_site` / `vfb_dataset` where they differ;
the KB probes fall back to the `vfb_*` keys when they don't (BANC, e.g., is
`BANC888` in both).

## Which release a built file is from: `owl_file`

The release pipeline (vfb-k8s, Argo `vfb-data-release`) no longer reads connectivity
files from the data server. Each run takes:

- **n→n**: `data_owl/connectome_*.owl.gz` from this repo's `main` (CATMAID n→n is
  built by the run itself from the live CATMAID server);
- **n→r**: `region_connectivity_*.owl.gz` from the root of
  [vfb-region-connectivity](https://github.com/VirtualFlyBrain/vfb-region-connectivity)'s
  `main`.

So the dashboard checks those files, not the data server: a rebuild merged to `main`
is what the next release loads. (The `connectome_*.owl` copies still at the top of
`/data/VFB/OWL/` on the data server are from the old Jenkins movers and are not
updated.)

`owl_file` reads the first 64 kB of the file (a local read for `path:`; a `Range`
request for `url:`, gzip-decoded as far as it goes) and judges the release it records:

| Header | Cell |
|---|---|
| version IRI `.../<Site>_import.owl` naming the current Site (either spelling) | 🟩 done |
| version IRI naming another Site | 🟧 needs update — built from another release |
| no version IRI, but `owl:versionInfo` (vfb-region-connectivity) equal to the current version | 🟩 done |
| `owl:versionInfo` for another version | 🟧 needs update |
| neither | 🟧 needs update — "release not recorded in the file" |
| file absent (repo) / 404 (`url:`) | ⬜ not started |

The version-IRI parser is kept in step with `connectivity/provenance.py` by
`tests/test_provenance.py`; the rest is covered by `tests/test_dashboard.py`.

### `built_version`

`version` is the version being **targeted** (now taken from the current Site). The
update probes (`gcs_versions`, `neuprint_upstream`) compare upstream against
`built_version` when it is present, falling back to `version`. No connectome sets it
at present; leave it unset so the dataset cell compares against the current Site.

## Common edits

- **Add a connectome** → append an entry under `connectomes:` with any one of its
  Sites as `vfb_site` (PDB spelling; add `kb_site` if the KB spells it differently),
  its `roi_dataset`, and a probe per stage.
- **A new release of a connectome** → nothing, if the new Site is linked from the old
  one by `term_replaced_by`.
- **Add a stage/column** → add one line under `stages:` and a `fill` probe for it
  on each connectome.

## Run locally

```bash
pip install pyyaml certifi
python dashboard/generate.py            # --strict: exit 1 if a check could not run
# writes dashboard/site/index.html and dashboard/site/STATUS.md (gitignored)
open dashboard/site/index.html
```

KB probes need `KB_USER` / `KB_PASSWORD` (environment or a gitignored `.env`).
`KB_TX_URL` overrides the KB endpoint, e.g. to use kbw on the VPN:
`KB_TX_URL=https://kbw.virtualflybrain.org/db/data/transaction/commit`.

## How the live check works

`pdb_cypher` POSTs Cypher to `pdb.virtualflybrain.org/db/data/transaction/commit`
(public, no auth) and treats a non-zero count as "live". Default queries:

- **neurons** — neurons cross-referenced to the connectome's `Site`
- **n→n** — `synapsed_to` edges among that Site's neurons
- **n→r** — `has_pre/postsynaptic_terminal_in` edges among that Site's neurons

PDB is the source of truth for `vfb_site` short_forms — if a live dot is missing
where you expect one, check the Site name against the live list:

```
curl -s -X POST https://pdb.virtualflybrain.org/db/data/transaction/commit \
  -H 'Content-Type: application/json' \
  -d '{"statements":[{"statement":"MATCH (s:Site) RETURN s.short_form ORDER BY s.short_form"}]}'
```

## Scope: progress, not correctness

This dashboard answers "how far has each connectome got?". It does **not** check whether
what was built is *right* — a cell is green when the artifact exists, regardless of its
contents. Known correctness defects are tracked in [`docs/ISSUES.md`](../docs/ISSUES.md).

Some of those are automatable and could become probes later (e.g. sampling served
`volume_man.obj` sizes and flagging a connectome whose meshes are too large to display —
IMG-1). Add them as new stage columns if so; a cell should never turn green on a check the
probe cannot actually make.

## How VFB dataset updates work (reference)

Canonical docs: **<https://virtualflybrain.org/docs/data/em/versioning/>** — read this
before extending the version/live logic.

For the *identity and curation* rules these mechanics sit on top of — root IDs as versions
rather than identities, why curation is re-derived rather than carried, when an image can be
reused, what `term_replaced_by` is for — see **[`docs/VERSIONING.md`](../docs/VERSIONING.md)**.
That file also records the traps that produced wrong answers here (mtime as a version
signal; KB vs PDB short_form spelling; matching Templates by `label`).

The mechanics that matter for the dashboard:

- **Each release is a new `Site` + `DataSet`.** A version bump creates new nodes; it
  does not overwrite the old ones in place. So a version's identity lives in its
  `Site` short_form (e.g. `male_cns_v0_9` → `male_cns_v1_0`).
- **The *current* version is flagged**, not just present. The `Connectome` label and
  the `is_data_source` flag move from the old Site to the new one, marking it the
  authoritative source. → The most reliable "what version is live now" signal is the
  Site carrying `is_data_source` / the `Connectome` label, **not** merely any Site
  whose short_form exists, which is what `kb_dataset` checks.
- **Old → new is linked** by a `term_replaced_by` edge — that's the upgrade chain.
- **Connectivity and images are replaced** with edges from the new data for neurons
  that are not deprecated. Deprecated neurons keep resolvable IDs but are excluded
  from connectivity results.

Implication: the earlier "in-place update under the same short_form" worry is largely
moot for VFB-loaded data (new Site per release) — but the *source-side* version
(neuPrint dataset key, CAVE materialization, BANC bucket) is still what tells us a new
release exists upstream before VFB has loaded it.

## Security note

The workflow passes the VirtualFlyBrain organisation secret `NEUPRINTAUTHTOKEN` to
the probes as `NEUPRINT_TOKEN`; never commit a token. Scripts under `src/` read
`$NEUPRINT_TOKEN`, else `~/neuprint_token.txt`.

**TLS.** `probes.py` verifies certificates against certifi's CA bundle, falling
back to an *unverified* connection only when the local trust store can't validate
the cert — a python.org macOS build ships with **zero** roots, and without the
fallback every probe would fail there. That trade is acceptable for the public
read-only endpoints (worst case: a wrong cell colour) but **not** for a request
carrying a credential, so `_urlopen` refuses to retry unverified when it sees an
auth header and raises `UnverifiedCredentialError` instead. The upstream check
then degrades to 🔳 unknown rather than transmitting the token to an
unauthenticated peer. Install `certifi` (it's in `dashboard/requirements.txt`) and
the fallback is never reached.

**KB credentials.** The KB (curation database, where records are authored before
release) wants HTTP Basic — `Basic realm="Neo4j"` — unlike public read-only PDB.
To enable KB probes, add two **repo secrets** under
*Settings → Secrets and variables → Actions*:

| Secret | Notes |
|---|---|
| `KB_USER` | use a **read-only** account |
| `KB_PASSWORD` | rotate independently of the user |

Locally, put the same keys in a gitignored `.env` at the repo root; `load_dotenv()`
in `generate.py` reads it with stdlib only, and **real environment variables always
win** so a stale local file can never shadow a CI secret. Both probes degrade to
🔳 unknown when the secrets are absent, so forks — which never receive secrets —
still build a dashboard.

**Cypher is write-guarded.** `connectomes.yaml` accepts arbitrary `query:`
strings. That is harmless against public PDB, but the same code path carries KB
credentials, so `_assert_read_only()` rejects any statement containing `CREATE`,
`MERGE`, `DELETE`, `DETACH`, `SET`, `REMOVE`, `DROP`, `FOREACH`, `LOAD`,
`TERMINATE`, `GRANT`, `REVOKE` — **or `CALL`**, which is how such a denylist would
otherwise be bypassed (`apoc.cypher.runWrite`, `apoc.do.when`). It is enforced
inside `_post_json()`, so a new probe cannot forget to call it. Word-boundary
matching keeps `DataSet`, `is_data_source` and `database_cross_reference` from
tripping it. Use a read-only account anyway — this guard should not be the only
thing standing between a YAML edit and a write.

**Server-side query budget.** Every Cypher POST carries
`max-execution-time: 60000`. A client timeout only ends our half of the
conversation — the transaction keeps running on PDB. Set above the 25s client
timeout on purpose, so it can only ever kill work we've already abandoned.
