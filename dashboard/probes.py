"""Status probes for the VFB connectome import dashboard.

Each probe answers ONE question about ONE stage-cell and is deliberately
failure-tolerant: any network/parse error degrades to an "unknown" state (or,
for the live check, to "not checked") rather than raising — so a flaky endpoint
never breaks dashboard generation in CI.

Probes are pure-stdlib (urllib) so CI needs no dependencies beyond PyYAML.

A fill probe returns (state, detail):
    state  in FILL_STATES
    detail is a short human string shown in the cell tooltip
A live probe returns (live, detail):
    live   is True / False / None   (None = not checked / not applicable)
An update probe returns (needs_update, detail):
    needs_update is True / False / None
"""

import base64
import glob
import gzip
import json
import os
import re
import ssl
import urllib.parse
import urllib.request
import urllib.error
import zlib

FILL_STATES = ("done", "needs_update", "in_progress", "not_started", "unknown",
               "not_applicable")

_HTTP_TIMEOUT = 25

# Server-side budget for a single Cypher statement, in ms.
#
# A client timeout only ends OUR side of the conversation — the transaction keeps
# running on the database. VFB has been bitten by exactly this: a runaway query
# took pdb.virtualflybrain.org down and carried on after the client had given up
# and been killed, with each retry stacking another copy onto an already
# struggling server. Neo4j's HTTP API honours `max-execution-time`; the
# documented `Neo4j-Transaction-Timeout` is ignored by this server.
#
# Deliberately ABOVE _HTTP_TIMEOUT: we abandon at 25s, so anything this budget
# kills is work we already stopped waiting for. That ordering means the budget
# can never turn a query we'd have accepted into a spurious ExecutionFailed.
_MAX_EXECUTION_MS = 60000

_index_cache = {}   # url -> {filename: (date_str, size_int)}

# Build a verified SSL context (prefer certifi's CA bundle if installed).
try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:                         # noqa: BLE001
    _SSL_CTX = ssl.create_default_context()
_UNVERIFIED_CTX = ssl._create_unverified_context()


# --------------------------------------------------------------------------- #
# safety rails
#
# These do not assume anything about what a credential is *allowed* to do. The
# KB account may be read-only today; it may not be tomorrow, and a different
# credential may be used later. The guard is the thing that stays true.
# --------------------------------------------------------------------------- #
class ReadOnlyViolation(Exception):
    """Raised rather than sending a statement that could mutate the graph."""


# Clauses that write, plus CALL. CALL is included because it is precisely how a
# denylist like this gets bypassed (apoc.cypher.runWrite, apoc.do.when, ...) —
# blocking it is what makes the rest of the list hold. No probe needs it.
_WRITE_CLAUSES = ("CREATE", "MERGE", "DELETE", "DETACH", "SET", "REMOVE", "DROP",
                  "FOREACH", "CALL", "LOAD", "TERMINATE", "GRANT", "REVOKE")
_WRITE_RE = re.compile(r"\b(%s)\b" % "|".join(_WRITE_CLAUSES), re.IGNORECASE)


def _assert_read_only(payload):
    """Reject any Cypher that isn't plainly a read.

    Matters because connectomes.yaml accepts arbitrary `query:` strings. That is
    harmless against public read-only PDB, but the same code path carries KB
    credentials — so a typo or an edit to that YAML must not be able to write.
    Word-boundary matching keeps identifiers like `DataSet`, `is_data_source`
    and `database_cross_reference` from tripping it.
    """
    for stmt in (payload or {}).get("statements") or []:
        hit = _WRITE_RE.search(stmt.get("statement") or "")
        if hit:
            raise ReadOnlyViolation(
                "refusing to send non-read-only Cypher (found %r)"
                % hit.group(1).upper())


# Env vars whose values must never reach the published page. KB_USER is
# deliberately absent: a username is not a secret, and blanket-replacing a
# common value like "neo4j" would corrupt legitimate text such as
# 'Basic realm="Neo4j"'.
_SECRET_ENV_VARS = ("KB_PASSWORD", "NEUPRINT_TOKEN")
_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")


# A secret shorter than this is not replaced in published text. Replacing a short
# value that also occurs in ordinary text gives it away: a 3-letter password that
# is also part of the package name turned every repo path on the page into
# "src/***KB_PASSWORD***_connectomics_import/...", which tells any reader the
# password. Credentials only travel in headers, so the literal never reaches a
# probe detail anyway; the base64 Basic token below is long and is still scrubbed.
_MIN_SCRUB_LEN = 12


def _secret_values():
    """Every string that must never be published — including DERIVED forms.

    Actions masks the literal secret in logs, but not transformations of it:
    base64("user:pass") is not the secret string, so neither Actions' masking nor
    a plain replace() of KB_PASSWORD would catch an Authorization header that
    leaked into an error message — and it decodes straight back to the password.
    """
    out = []
    for name in _SECRET_ENV_VARS:
        val = os.environ.get(name)
        if val and len(val) >= _MIN_SCRUB_LEN:
            out.append((val, name))
    user, password = os.environ.get("KB_USER"), os.environ.get("KB_PASSWORD")
    if user and password:
        basic = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8"))
        out.append((basic.decode("ascii"), "KB_BASIC_AUTH"))
    return out


def _scrub(text):
    """Strip known secrets from a string headed for site/index.html.

    GitHub Actions masks secrets in *logs*, but the dashboard writes probe
    details into a page it publishes to GitHub Pages — that masking does not
    apply there, so it has to happen here.
    """
    if not text:
        return text
    out = str(text)
    for val, name in _secret_values():
        out = out.replace(val, "***%s***" % name)
    return _USERINFO_RE.sub("://***:***@", out)


def kb_auth_header():
    """Basic auth header for the KB, or None when no credential is configured.

    The KB answers 401 with `Basic realm="Neo4j"`. Sent as a header rather than
    URL userinfo so it cannot end up inside an exception string.
    """
    user = os.environ.get("KB_USER")
    password = os.environ.get("KB_PASSWORD")
    if not user or not password:
        return None
    token = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8"))
    return {"Authorization": "Basic " + token.decode("ascii")}


# --------------------------------------------------------------------------- #
# low-level HTTP helpers
# --------------------------------------------------------------------------- #
class UnverifiedCredentialError(Exception):
    """Raised instead of re-sending a credential over an unverified connection."""


# Header names that carry a secret. Checked case-insensitively, because
# urllib rewrites header keys with str.capitalize().
_SECRET_HEADERS = frozenset((
    "authorization", "proxy-authorization", "cookie", "x-api-key",
    "api-key", "token", "x-auth-token", "private-token",
))


def _carries_credential(req):
    names = list(req.headers) + list(getattr(req, "unredirected_hdrs", None) or {})
    return any(n.lower() in _SECRET_HEADERS for n in names)


def _urlopen(req):
    """Open a request, falling back to an unverified context only if the local
    trust store can't validate the cert.

    The fallback exists because a machine with an empty CA store (a python.org
    macOS build has zero roots) would otherwise fail every probe. For the public
    read-only endpoints that trade is fine — the worst case is a wrong colour on
    a dashboard cell.

    It is NOT fine for a request carrying a credential: retrying unverified would
    hand the secret (e.g. NEUPRINT_TOKEN) to an unauthenticated peer. Those are
    allowed to fail, and the calling probe degrades to "unknown" — which is
    exactly what it already does when the token is missing entirely.
    """
    if not req.has_header("User-agent"):
        # The VFB data server answers 403 to urllib's default User-Agent.
        req.add_header("User-agent", "vfb-connectome-dashboard")
    try:
        return urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT, context=_SSL_CTX)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            raise
        if _carries_credential(req):
            raise UnverifiedCredentialError(
                "refusing to retry an authenticated request without TLS "
                "verification (%s) — install certifi or fix the CA store" % e.reason
            ) from e
        return urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT,
                                      context=_UNVERIFIED_CTX)


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with _urlopen(req) as r:
        return r.read().decode("utf-8", "replace")


def _post_json(url, payload, headers=None):
    """POST a Neo4j transaction payload. This is the ONLY way the dashboard talks
    to PDB — no vfb_connect, no driver, no session to initialise: a probe is just
    'send Cypher, check the response'.

    Every Cypher statement passes _assert_read_only here, so the guard cannot be
    sidestepped by a new probe forgetting to call it.
    """
    _assert_read_only(payload)
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "application/json",
            "max-execution-time": str(_MAX_EXECUTION_MS)}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    with _urlopen(req) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# --------------------------------------------------------------------------- #
# owl_index — is a matching OWL live on the VFB data server?
# --------------------------------------------------------------------------- #
_INDEX_RE = re.compile(
    r'<a href="([^"/]+)">[^<]*</a>\s+'
    r'(\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2})\s+(\d+|-)'
)


def _fetch_index(url):
    if url not in _index_cache:
        entries = {}
        try:
            html = _get(url)
            for name, date, size in _INDEX_RE.findall(html):
                entries[name] = (date, int(size) if size.isdigit() else 0)
        except Exception as e:            # noqa: BLE001 — degrade, never raise
            _index_cache[url] = {"__error__": str(e)}
            return _index_cache[url]
        _index_cache[url] = entries
    return _index_cache[url]


def _owl_index_hit(cfg, ctx):
    """(name, date, size) of the newest data-server file matching cfg['match'],
    or (state, detail) when there is none / the server is unreachable."""
    index = _fetch_index(ctx["owl_index_url"])
    if "__error__" in index:
        return None, ("unknown", "data server unreachable: " + index["__error__"])
    pattern = re.compile(cfg.get("match", "$^"), re.IGNORECASE)
    hits = [(n, d, s) for n, (d, s) in index.items() if pattern.search(n)]
    if not hits:
        return None, ("not_started", "no matching OWL on data server")
    hits.sort(key=lambda h: h[1], reverse=True)   # newest by mtime string
    return hits[0], None


def probe_owl_index(cfg, ctx, connectome=None, stage_id=None):
    hit, failed = _owl_index_hit(cfg, ctx)
    if failed:
        return failed
    name, date, size = hit
    return "done", "uploaded: %s (%s, %.0f MB)" % (name, date, size / 1e6)


# --------------------------------------------------------------------------- #
# owl_header — which release is the uploaded OWL built from?
# --------------------------------------------------------------------------- #
# Builds stamp the source release into the OWL header as a version IRI
# <base>/<Site>_import.owl (src/.../connectivity/provenance.py, written by
# connectivity/owl_writer.py). Reading the first few kB of the uploaded file —
# the data server honours Range requests — recovers the Site without relying on
# the filename or on a hand-maintained built_version. Kept in step with
# provenance.site_from_owl_header by tests/test_dashboard_owl_header.py.
_OWL_HEAD_BYTES = 65536
_VERSION_IRI_RE = re.compile(
    r"http://virtualflybrain\.org/data/VFB/OWL/([A-Za-z0-9_.-]+?)_import\.owl")


def site_from_owl_header(text):
    """Site stamped into an OWL header's version IRI (OFN or RDF/XML), else None."""
    m = re.search(r"Ontology\(\s*<[^>]+>\s*<([^>]+)>", text)
    if not m:
        m = re.search(r"versionIRI[^>]*?rdf:resource=\"([^\"]+)\"", text)
    if not m:
        return None
    v = _VERSION_IRI_RE.fullmatch(m.group(1))
    return v.group(1) if v else None


def _dc_source_from_owl_header(text):
    m = re.search(r"Annotation\(<http://purl\.org/dc/(?:terms|elements/1\.1)/source> \"([^\"]*)\"\)",
                  text)
    return m.group(1) if m else None


def _same_site(a, b):
    """KB and PDB spell some Sites differently (male-cns_v1_0 / male_cns_v1_0)."""
    norm = lambda s: (s or "").lower().replace("-", "_")   # noqa: E731
    return bool(a) and norm(a) == norm(b)


def _version_info(text):
    """owl:versionInfo from an RDF/XML header (vfb-region-connectivity), else None."""
    m = re.search(r"<owl:versionInfo[^>]*>\s*([^<]+?)\s*<", text)
    return m.group(1) if m else None


def _rdf_dc_source(text):
    m = re.search(r"<dcterms:source[^>]*>\s*([^<]+?)\s*<", text)
    return m.group(1) if m else None


def _get_bytes(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with _urlopen(req) as r:
        return r.read(_OWL_HEAD_BYTES)


def _gunzip_head(data):
    """Decompress the start of a gzip stream; a truncated tail is expected."""
    return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data)


def _owl_head(cfg, ctx):
    """(header text, where) for the file a cell names, or (None, (state, detail)).

    Three sources, by key:
      path:  a file in this repo (the release pipeline loads data_owl/*.owl.gz
             from main, so the checkout IS what the next release loads)
      url:   a remote file, e.g. vfb-region-connectivity on GitHub; only the
             first 64 kB is fetched (Range), gzip decoded as far as it goes
      match: the newest matching file on the VFB data server
    """
    if cfg.get("path"):
        rel = cfg["path"]
        full = os.path.join(ctx["repo_root"], rel)
        if not os.path.exists(full):
            return None, ("not_started", "no %s in repo" % rel)
        opener = gzip.open if full.endswith(".gz") else open
        with opener(full, "rb") as f:
            raw = f.read(_OWL_HEAD_BYTES)
        return raw.decode("utf-8", "replace"), "repo: " + rel
    if cfg.get("url"):
        url = cfg["url"]
        try:
            raw = _get_bytes(url, headers={"Range": "bytes=0-%d" % (_OWL_HEAD_BYTES - 1)})
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, ("not_started", "not published: %s" % url)
            return None, ("unknown", "could not read %s: %s" % (url, e))
        except Exception as e:            # noqa: BLE001 — degrade, never raise
            return None, ("unknown", "could not read %s: %s" % (url, e))
        if url.endswith(".gz"):
            try:
                raw = _gunzip_head(raw)
            except zlib.error as e:
                return None, ("unknown", "%s is not gzip: %s" % (url, e))
        return raw.decode("utf-8", "replace"), url.rsplit("/", 1)[-1]
    hit, failed = _owl_index_hit(cfg, ctx)
    if failed:
        return None, failed
    name, date, size = hit
    where = "data server: %s (%s, %.0f MB)" % (name, date, size / 1e6)
    try:
        head = _get(ctx["owl_index_url"] + name,
                    headers={"Range": "bytes=0-%d" % (_OWL_HEAD_BYTES - 1)})
    except Exception as e:                # noqa: BLE001
        return None, ("unknown", "%s; could not read its header: %s" % (where, e))
    return head, where


def judge_owl_head(head, connectome):
    """(state, detail) for an OWL header against the connectome's target release.

    The release is read from the file itself, in this order:
      version IRI .../<Site>_import.owl (connectivity builds in this repo)
          -> compared with the target Site (kb_site / vfb_site)
      owl:versionInfo (vfb-region-connectivity)
          -> compared with the target version
    Matching -> done; another release -> needs_update; nothing recorded ->
    needs_update ("release not recorded in the file").
    """
    target = connectome.get("kb_site") or connectome.get("vfb_site")
    site = site_from_owl_header(head)
    if site:
        source = _dc_source_from_owl_header(head)
        built = "built from " + (source if source and site in source else "Site " + site)
        if any(_same_site(site, t) for t in
               (connectome.get("kb_site"), connectome.get("vfb_site")) if t):
            return "done", built
        return "needs_update", "%s; current Site is %s" % (built, target)
    vi = _version_info(head)
    if vi:
        source = _rdf_dc_source(head)
        built = "built from %s" % (source or "version " + vi)
        want = connectome.get("version")
        if not want:
            return "unknown", "%s; no target version to compare with" % built
        if _parse_version(vi) == _parse_version(want):
            return "done", built
        return "needs_update", "%s; current version is %s (Site %s)" % (built, want, target)
    return "needs_update", "release not recorded in the file"


def probe_owl_file(cfg, ctx, connectome=None, stage_id=None):
    """Fill probe: which release a built OWL is from, judged against the target."""
    head, where = _owl_head(cfg, ctx)
    if head is None:
        return where                       # (state, detail) of the failure
    state, detail = judge_owl_head(head, connectome)
    return state, "%s; %s" % (where, detail)


# --------------------------------------------------------------------------- #
# repo_glob — is a matching artifact present in this repo?
# --------------------------------------------------------------------------- #
def probe_repo_glob(cfg, ctx, connectome=None, stage_id=None):
    pat = os.path.join(ctx["repo_root"], cfg.get("match", ""))
    hits = sorted(glob.glob(pat))
    if not hits:
        return "not_started", "no matching file in repo"
    return "done", "in repo: " + os.path.relpath(hits[-1], ctx["repo_root"])


# --------------------------------------------------------------------------- #
# jenkins — status of a build job
# --------------------------------------------------------------------------- #
def probe_jenkins(cfg, ctx, connectome=None, stage_id=None):
    base = (ctx.get("jenkins_base") or "").rstrip("/")
    job = cfg.get("job") or ""
    if not base or not job:
        return "unknown", "jenkins job not configured"
    url = "%s/job/%s/lastBuild/api/json?tree=building,result,timestamp" % (base, job)
    try:
        info = json.loads(_get(url))
    except Exception as e:                # noqa: BLE001
        return "unknown", "jenkins unreachable: %s" % e
    if info.get("building"):
        return "in_progress", "Jenkins job '%s' is running" % job
    result = info.get("result")
    if result == "SUCCESS":
        return "done", "Jenkins job '%s' succeeded" % job
    if result in ("FAILURE", "UNSTABLE", "ABORTED"):
        return "in_progress", "Jenkins job '%s' last result: %s" % (job, result)
    return "unknown", "Jenkins job '%s' state unclear" % job


# --------------------------------------------------------------------------- #
# neuprint_upstream — is a newer version available upstream? (update probe)
# --------------------------------------------------------------------------- #
def _parse_version(s):
    """'v1.2.3' or '1.2' -> (1, 2, 3); non-numeric -> ()."""
    nums = re.findall(r"\d+", str(s).lstrip("vV"))
    return tuple(int(n) for n in nums)


def _built_version(connectome):
    """The version the BUILT ARTIFACTS came from — what an update probe must
    compare against.

    `version` in the manifest is the version being TARGETED, which is not the
    same thing once a migration is under way: BANC targets v888 while the OWL on
    the data server is still built from v626. Comparing the target against
    upstream would report "up to date" and hide the stale artifact, because
    artifact filenames carry no version for `owl_index` to discriminate on.

    Connectomes that are not mid-migration omit `built_version` and get the old
    behaviour.
    """
    return connectome.get("built_version") or connectome.get("version")


def probe_neuprint_upstream(cfg, ctx, connectome):
    """Compare the connectome's local version to the newest version neuPrint
    offers. neuPrint's /api/dbmeta/datasets (== Client.fetch_datasets) keys each
    dataset as 'name:vX.Y.Z', so the latest version is the max key suffix.
    Requires NEUPRINT_TOKEN (the endpoint is authenticated)."""
    token = os.environ.get("NEUPRINT_TOKEN")
    ds = connectome.get("neuprint_dataset")
    if not token or not ds:
        return None, "upstream check skipped (no NEUPRINT_TOKEN or dataset)"
    try:
        data = json.loads(_get(
            "https://neuprint.janelia.org/api/dbmeta/datasets",
            headers={"Authorization": "Bearer " + token},
        ))
    except Exception as e:                # noqa: BLE001
        return None, "neuprint unreachable: %s" % e
    candidates = []
    for key, val in (data or {}).items():
        name, _, ver = key.partition(":")
        if name == ds and ver:
            candidates.append((_parse_version(ver), ver, (val or {}).get("last-mod")))
    if not candidates:
        return None, "dataset '%s' not found upstream" % ds
    candidates.sort()
    _, latest, last_mod = candidates[-1]
    local = _built_version(connectome)
    if not local:
        return None, "upstream latest %s (no local version to compare)" % latest
    if _parse_version(local) < _parse_version(latest):
        return True, "upstream %s available (current Site %s; upstream mod %s)" % (latest, local, last_mod)
    return False, "up to date (upstream latest %s)" % latest


# --------------------------------------------------------------------------- #
# pdb_cypher — is it actually LIVE in the current release? (live probe)
# --------------------------------------------------------------------------- #
def probe_gcs_versions(cfg, ctx, connectome):
    """Update probe: list version folders in a public GCS bucket prefix and
    compare the newest to the connectome's local version. Tokenless — uses the
    public JSON storage API. e.g. BANC: bucket=lee-lab_...-connectome,
    prefix=neuron_connectivity/, pattern='v(\\d+)' -> v626, v888."""
    bucket = cfg.get("bucket")
    prefix = cfg.get("prefix", "")
    if not bucket:
        return None, "gcs check skipped (no bucket)"
    url = ("https://storage.googleapis.com/storage/v1/b/%s/o?prefix=%s&delimiter=/"
           % (urllib.parse.quote(bucket), urllib.parse.quote(prefix)))
    try:
        data = json.loads(_get(url))
    except Exception as e:                # noqa: BLE001
        return None, "gcs unreachable: %s" % e
    pat = re.compile(cfg.get("pattern", r"v(\d+)"))
    versions = []
    for p in data.get("prefixes", []):
        m = pat.search(p)
        if m:
            token = m.group(1) if m.groups() else m.group(0)
            versions.append((_parse_version(token), token))
    if not versions:
        return None, "no versioned folders under gs://%s/%s" % (bucket, prefix)
    versions.sort()
    latest = versions[-1][1]
    local = _built_version(connectome)
    if not local:
        return None, "gcs latest v%s (no local version to compare)" % latest
    if _parse_version(local) < _parse_version(latest):
        return True, "gcs v%s available (current Site v%s)" % (latest, local)
    return False, "up to date (gcs latest v%s)" % latest



_CODEX_TILE_RE = r'dataset_tile_title">\s*%s\s*<small>\s*v(\d+(?:\.\d+)*)'


def probe_codex_version(cfg, ctx, connectome):
    """Update probe: the version FlyWire Codex serves for a dataset, read from the
    dataset tiles on its public home page (cfg `dataset`, e.g. FAFB). Codex's API
    needs a Google sign-in, and the page shows only the version Codex serves, not
    a list, so this says whether that version is newer than ours."""
    name = cfg.get("dataset")
    if not name:
        return None, "codex check skipped (no dataset)"
    try:
        page = _get(cfg.get("url", "https://codex.flywire.ai/"))
    except Exception as e:                # noqa: BLE001
        return None, "codex unreachable: %s" % e
    m = re.search(_CODEX_TILE_RE % re.escape(name), page)
    if not m:
        return None, "could not find a %s version on the Codex home page" % name
    latest = m.group(1)
    local = _built_version(connectome)
    if not local:
        return None, "codex %s v%s (no local version to compare)" % (name, latest)
    if _parse_version(local) < _parse_version(latest):
        return True, "codex serves %s v%s (current Site v%s)" % (name, latest, local)
    return False, "up to date (codex serves %s v%s)" % (name, latest)


def _default_live_query(stage_id, site):
    """Stage-aware default Cypher; returns None if no sensible default."""
    if not site:
        return None
    if stage_id == "dataset":
        # Existence of the Site node itself, not neurons hanging off it: the
        # dataset record can be published a release before any neuron is.
        return "MATCH (s:Site {short_form:'%s'}) RETURN count(s) AS c" % site
    base = ("MATCH (n)-[:database_cross_reference|hasDbXref]-"
            "(:Site {short_form:'%s'}) " % site)
    if stage_id == "neurons":
        return base + "RETURN count(DISTINCT n) AS c"
    if stage_id == "n2n":
        return (base + "WITH n LIMIT 3000 "
                "MATCH (n)-[r:synapsed_to]-() RETURN count(r) AS c")
    if stage_id == "n2r":
        return (base + "WITH n LIMIT 3000 MATCH (n)-[r:has_presynaptic_terminals_in|"
                "has_postsynaptic_terminal_in|has_synaptic_IO_in_region]-() "
                "RETURN count(r) AS c")
    return None   # skel / types have no default -> no dot


def probe_pdb_cypher(cfg, ctx, connectome, stage_id):
    query = cfg.get("query")
    if not query:
        query = _default_live_query(stage_id, connectome.get("vfb_site"))
    if not query:
        return None, "no live query for this cell"
    try:
        res = _post_json(ctx["pdb_tx_url"], {"statements": [{"statement": query}]})
    except Exception as e:                # noqa: BLE001
        return None, "PDB unreachable: %s" % e
    if res.get("errors"):
        return None, "PDB query error: %s" % res["errors"]
    try:
        count = res["results"][0]["data"][0]["row"][0]
    except (KeyError, IndexError, TypeError):
        return None, "PDB returned no rows"
    live = bool(count and count > 0)
    return live, ("live: %s in release" % count) if live else "not live in current release"


# --------------------------------------------------------------------------- #
# manual — fixed state (last resort)
# --------------------------------------------------------------------------- #
def probe_manual(cfg, ctx, connectome=None, stage_id=None):
    state = cfg.get("state", "unknown")
    if state not in FILL_STATES:
        state = "unknown"
    return state, "set manually in manifest"


def probe_pdb_exists(cfg, ctx, connectome, stage_id):
    """Fill probe: present in PDB -> done, else not_started. For stages whose
    'done' and 'live' are the same fact (e.g. neurons loaded)."""
    live, detail = probe_pdb_cypher(cfg, ctx, connectome, stage_id)
    if live is True:
        return "done", detail
    if live is False:
        return "not_started", detail
    return "unknown", detail


def probe_kb_cypher(cfg, ctx, connectome, stage_id):
    """Same as `probe_pdb_cypher` but against the KB, using the KB's short_form.

    Needed because "done" and "live" are NOT the same fact for a version still
    being prepared: neurons can be fully loaded in the KB for a release that PDB
    has not published yet. Probing PDB alone reports not_started and so claims
    the loading has not begun.
    """
    headers = kb_auth_header()
    if not headers:
        return None, "KB_USER / KB_PASSWORD not set — cannot check the KB"
    url = ctx.get("kb_tx_url")
    if not url:
        return None, "no kb_tx_url configured in manifest meta"
    query = cfg.get("query")
    if not query:
        site = connectome.get("kb_site") or connectome.get("vfb_site")
        query = _default_live_query(stage_id, site)
    if not query:
        return None, "no KB query for this cell"
    try:
        res = _post_json(url, {"statements": [{"statement": query}]}, headers=headers)
    except Exception as e:                # noqa: BLE001
        return None, "KB unreachable: %s" % e
    if res.get("errors"):
        return None, "KB query error: %s" % res["errors"]
    try:
        count = res["results"][0]["data"][0]["row"][0]
    except (KeyError, IndexError, TypeError):
        return None, "KB returned no rows"
    present = bool(count and count > 0)
    return present, (("%s in KB" % count) if present else "nothing in KB")


def probe_kb_exists(cfg, ctx, connectome, stage_id):
    """Fill probe: curated in the KB -> done, else not_started."""
    present, detail = probe_kb_cypher(cfg, ctx, connectome, stage_id)
    if present is True:
        return "done", detail
    if present is False:
        return "not_started", detail
    return "unknown", detail


# --------------------------------------------------------------------------- #
# pdb_dataset — does this version's Site / DataSet record exist yet?
# --------------------------------------------------------------------------- #
_SITE_Q = ("MATCH (s:Site {short_form:$sf}) "
           "RETURN 'Connectome' IN labels(s) AS conn, s.is_data_source AS flag")
_DS_Q = "MATCH (d:DataSet {short_form:$df}) RETURN count(d) AS c"


def _truthy(v):
    """PDB returns some booleans wrapped in a single-element list
    (is_data_source comes back as [True], not True)."""
    if isinstance(v, (list, tuple)):
        return any(bool(x) for x in v)
    return bool(v)


_NEURON_DS_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
                "WHERE NOT n:Deprecated AND NOT n:DataSet AND NOT n:pub "
                "OPTIONAL MATCH (n)-[:has_source]->(d:DataSet) "
                "WITH n, collect(DISTINCT d.short_form) AS ds "
                "UNWIND CASE WHEN ds = [] THEN [null] ELSE ds END AS d "
                "RETURN d, count(n) ORDER BY count(n) DESC")
_NEURON_N_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
               "WHERE NOT n:Deprecated AND NOT n:DataSet AND NOT n:pub "
               "RETURN count(n)")


def _dataset_record_probe(ctx, connectome, store, url_key, site_key, ds_key,
                          headers=None, single=True):
    """Shared implementation of the 'Dataset record' stage check.

    Per VFB versioning (https://virtualflybrain.org/docs/data/em/versioning/)
    each release is a NEW Site, and the `Connectome` label + `is_data_source`
    flag MOVE to it when it becomes authoritative. The cell is:

      no Site at all                                   -> not_started
      Site exists, is_data_source unset                -> in_progress
      Site has neurons, but no DataSet is the
        has_source of every one of them                -> in_progress
      a DataSet named in the manifest is missing, or
        does not cover the Site's neurons              -> in_progress
      otherwise                                        -> done

    Connectome Sites have no direct edge to their DataSet: the link is through
    the neurons (Individual -database_cross_reference-> Site, and
    Individual -has_source-> DataSet), so that is what is checked. DataSet and
    pub nodes cross-referenced to the Site (CATMAID) are not neurons and are
    left out. A DataSet
    named in the manifest is an extra assertion, not required. A Site with no
    neurons yet (the record can come first) is judged on the Site alone, plus
    the named DataSet's existence if there is one. With single=False
    (`single_dataset: false`: CATMAID, one DataSet per paper) every neuron
    needs a DataSet but no one DataSet has to cover them all.

    Runs against either store. KB and PDB do NOT share short_form spelling —
    the KB writes e.g. `male-cns_v1_0` and PDB publishes it as `male_cns_v1_0`
    — so each store gets its own manifest key, falling back to the PDB one when
    a connectome does not need to distinguish them.
    """
    site = connectome.get(site_key) or connectome.get("vfb_site")
    if not site:
        return "unknown", "no %s in manifest" % site_key
    url = ctx.get(url_key)
    if not url:
        return "unknown", "no %s configured in manifest meta" % url_key
    named = connectome.get(ds_key) or connectome.get("vfb_dataset")
    stmts = [{"statement": _SITE_Q, "parameters": {"sf": site}},
             {"statement": _NEURON_DS_Q, "parameters": {"sf": site}},
             {"statement": _NEURON_N_Q, "parameters": {"sf": site}}]
    if named:
        stmts.append({"statement": _DS_Q, "parameters": {"df": named}})
    try:
        res = _post_json(url, {"statements": stmts}, headers=headers)
    except Exception as e:                # noqa: BLE001
        return "unknown", "%s unreachable: %s" % (store, e)
    if res.get("errors"):
        return "unknown", "%s query error: %s" % (store, res["errors"])

    results = res.get("results") or []

    def rows(i):
        try:
            return [list(r.get("row") or []) for r in (results[i].get("data") or [])]
        except (IndexError, AttributeError):
            return None

    site_rows, ds_rows, n_rows = rows(0), rows(1), rows(2)
    if not site_rows:
        return "not_started", "no Site '%s' in %s yet" % (site, store)
    if len(site_rows[0]) < 2 or ds_rows is None or not n_rows:
        # Response shape changed under us — say "unknown" rather than silently
        # reporting every connectome as in_progress.
        return "unknown", ("unexpected %s response shape for Site '%s'"
                           % (store, site))
    conn, flag = site_rows[0][0], site_rows[0][1]

    problems, notes = [], []
    if not _truthy(flag):
        problems.append("is_data_source unset — not yet the current source")

    # (DataSet or None, neuron count); None counts neurons with no DataSet.
    counts = [(r[0], r[1] or 0) for r in ds_rows if len(r) >= 2]
    no_ds = sum(n for d, n in counts if d is None)
    by_ds = [(d, n) for d, n in counts if d is not None]
    total = n_rows[0][0] or 0
    covering = [d for d, n in by_ds if n == total]
    if not total:
        notes.append("no neurons yet")
        if named:
            try:
                named_n = results[3]["data"][0]["row"][0]
            except (IndexError, KeyError, TypeError):
                named_n = None
            if named_n == 0:
                problems.append("DataSet '%s' missing" % named)
            elif named_n:
                notes.append("DataSet %s present" % named)
    else:
        if no_ds:
            problems.append("%d neurons have no DataSet" % no_ds)
        if single and not covering:
            problems.append("no DataSet is the source of every neuron (%s)"
                            % ", ".join("%s: %d" % dn for dn in by_ds[:4]))
        if named and named not in covering:
            got = dict(by_ds).get(named, 0)
            problems.append("manifest DataSet '%s' is the source of %d neurons"
                            % (named, got))
        if not single:
            notes.append("%d neurons across %d DataSets" % (total, len(by_ds)))
        elif covering:
            notes.append("DataSet %s is the source of all %d neurons"
                         % ("/".join(covering), total))
        extra = [(d, n) for d, n in by_ds if d not in covering]
        if single and extra:
            notes.append("also: " + ", ".join("%s on %d" % dn for dn in extra[:4]))
    if not _truthy(conn):
        notes.append("warning: no Connectome label")

    detail = "Site '%s' in %s" % (site, store)
    if problems:
        return "in_progress", "%s: %s; %s" % (detail, "; ".join(problems),
                                              "; ".join(notes))
    return "done", "%s is current data source; %s" % (detail, "; ".join(notes))


def probe_pdb_dataset(cfg, ctx, connectome, stage_id=None):
    """'Dataset record' as PUBLISHED — the record is live in the current release."""
    return _dataset_record_probe(ctx, connectome, "PDB", "pdb_tx_url",
                                 "vfb_site", "vfb_dataset",
                                 single=cfg.get("single_dataset", True))


def probe_kb_dataset(cfg, ctx, connectome, stage_id=None):
    """'Dataset record' as CURATED — the record has been authored in the KB.

    Use this rather than `pdb_dataset` for the dataset cell: creating the Site /
    DataSet nodes is a curation step that happens in the KB, and PDB only catches
    up at the next release. Probing PDB for a target version that has been built
    but not yet released reports `not_started`, which reads as "nobody has begun"
    when in fact the work is done and waiting — the one claim this dashboard is
    not allowed to make. The `live` dot is what tracks reaching PDB.

    Needs KB_USER / KB_PASSWORD; degrades to "unknown" without them.
    """
    headers = kb_auth_header()
    if not headers:
        return "unknown", "KB_USER / KB_PASSWORD not set — cannot check the KB"
    return _dataset_record_probe(ctx, connectome, "KB", "kb_tx_url",
                                 "kb_site", "kb_dataset", headers=headers,
                                 single=cfg.get("single_dataset", True))


# --------------------------------------------------------------------------- #
# shared Cypher helper
# --------------------------------------------------------------------------- #
class StoreUnavailable(Exception):
    """The store can't be queried (no credentials / no URL configured)."""


class NotConfigured(Exception):
    """The manifest lacks what this probe needs (e.g. no roi_dataset)."""


def _cypher(ctx, store, query, params=None):
    """Rows of one read-only statement against 'kb' or 'pdb'. Raises on failure."""
    if store == "kb":
        headers = kb_auth_header()
        if not headers:
            raise StoreUnavailable("KB_USER / KB_PASSWORD not set — cannot check the KB")
        url = ctx.get("kb_tx_url")
    else:
        headers, url = None, ctx.get("pdb_tx_url")
    if not url:
        raise StoreUnavailable("no %s_tx_url configured in manifest meta" % store)
    stmt = {"statement": query}
    if params:
        stmt["parameters"] = params
    res = _post_json(url, {"statements": [stmt]}, headers=headers)
    if res.get("errors"):
        raise RuntimeError("%s query error: %s" % (store.upper(), res["errors"]))
    return [r.get("row") for r in (res["results"][0].get("data") or [])]


def _store_site(connectome, store):
    """The connectome's Site short_form as spelt in that store."""
    if store == "kb":
        return connectome.get("kb_site") or connectome.get("vfb_site")
    return connectome.get("vfb_site")


# --------------------------------------------------------------------------- #
# target resolution — which Site is current for each connectome?
# --------------------------------------------------------------------------- #
# The manifest names A Site for each connectome; that is only an anchor. Each
# release is a new Site, linked from the old one by term_replaced_by, so the
# current target is the end of that chain. Following it at build time means a
# version bump (MANC 1.2.1 -> 1.2.3) needs no manifest edit.
_TARGET_Q = ("MATCH (s:Site) WHERE s.short_form IN $sfs "
             "MATCH (s)-[:term_replaced_by*0..8]->(t:Site) "
             "WHERE NOT (t)-[:term_replaced_by]->(:Site) "
             "RETURN DISTINCT t.short_form, t.label")
_PDB_SITES_Q = "MATCH (s:Site) RETURN s.short_form"
_pdb_sites_cache = {}


def _norm_site(sf):
    return (sf or "").lower().replace("-", "_")


def version_from_label(label):
    """'Neuprint web interface - MANC:v1.2.3' -> '1.2.3'; 'BANC ... v888' -> '888'."""
    m = re.search(r"v(\d+(?:\.\d+)*)\s*$", label or "")
    return m.group(1) if m else None


def _pdb_spelling(ctx, sf):
    """PDB's spelling of a KB short_form (male-cns_v1_0 -> male_cns_v1_0), or None."""
    if "map" not in _pdb_sites_cache:
        _pdb_sites_cache["map"] = {_norm_site(r[0]): r[0]
                                   for r in _cypher(ctx, "pdb", _PDB_SITES_Q)}
    return _pdb_sites_cache["map"].get(_norm_site(sf))


def resolve_target(ctx, connectome):
    """Return (connectome with the current Site filled in, note).

    Asks the KB first (where a new release is curated), then PDB. When the chain
    moves past the manifest's Site, manifest dataset names are dropped: they
    belong to the older release. On any failure the manifest values stand.
    """
    c = dict(connectome)
    anchors = [x for x in (c.get("kb_site"), c.get("vfb_site")) if x]
    if not anchors:
        return c, ""
    searched = []
    for store in ("kb", "pdb"):
        try:
            rows = _cypher(ctx, store, _TARGET_Q, {"sfs": anchors})
        except StoreUnavailable:
            continue
        except Exception as e:            # noqa: BLE001
            return c, _scrub("could not resolve the current Site in %s: %s"
                             % (store.upper(), e))
        if len(rows) != 1:
            if rows:
                return c, ("%s has %d candidate current Sites (%s); using the manifest"
                           % (store.upper(), len(rows), ", ".join(r[0] for r in rows)))
            searched.append(store.upper())
            continue
        sf, label = rows[0]
        version = version_from_label(label)
        moved = not any(_same_site(sf, a) for a in anchors)
        try:
            pdb_sf = _pdb_spelling(ctx, sf)
        except Exception:                 # noqa: BLE001
            pdb_sf = None
        # From PDB, sf is PDB's spelling; the KB probes' fallback normalises it.
        c["kb_site"] = sf if (store == "kb" or moved) else c.get("kb_site") or sf
        c["vfb_site"] = pdb_sf or sf
        if version:
            c["version"] = version
        note = "current Site %s (from %s)" % (sf, store.upper())
        if moved:
            for k in ("vfb_dataset", "kb_dataset"):
                c.pop(k, None)
            note += "; manifest names %s, superseded via term_replaced_by" % anchors[0]
        if not pdb_sf:
            note += "; not in PDB yet"
        return c, note
    if searched:
        # A new dataset whose Site hasn't been created yet: not a broken check.
        return c, "Site %s not in %s yet; using the manifest" % (
            anchors[0], " or ".join(searched))
    return c, "current Site not resolved (no store reachable); using the manifest"


# --------------------------------------------------------------------------- #
# KB / PDB count probes for the curation stages
#
# Each takes `store: kb` (default — where curation lands first) or `store: pdb`,
# and can also be the cell's `live:` probe, which runs it against PDB.
# --------------------------------------------------------------------------- #
def _pct(a, b):
    return "%.1f%%" % (100.0 * a / b) if b else "n/a"


def _first_url(v):
    """in_register_with file properties come back as single-element lists."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return v if isinstance(v, str) and v.startswith("http") else None


def _url_exists(url):
    req = urllib.request.Request(url, method="HEAD")
    try:
        with _urlopen(req) as r:
            return 200 <= r.status < 400
    except urllib.error.HTTPError:
        return False


_IMAGES_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
             "WHERE NOT n:Deprecated "
             "OPTIONAL MATCH (n)<-[:depicts]-()-[r:in_register_with]->() "
             "WITH n, max(CASE WHEN r.swc IS NOT NULL OR r.obj IS NOT NULL "
             "THEN 1 ELSE 0 END) AS img "
             "RETURN count(n), sum(img)")
_IMAGE_SAMPLE_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
                   "WHERE NOT n:Deprecated WITH n ORDER BY rand() LIMIT 200 "
                   "MATCH (n)<-[:depicts]-()-[r:in_register_with]->() "
                   "WHERE r.swc IS NOT NULL OR r.obj IS NOT NULL "
                   "WITH n, collect([r.obj, r.swc]) AS files "
                   "RETURN n.short_form, files LIMIT $k")


def probe_images(cfg, ctx, connectome, stage_id=None):
    """Skeletons / meshes: share of the Site's neurons with a registered swc or obj,
    plus a HEAD check of the files of a random sample of those neurons on the
    data server. A neuron passes if any of its registered files is served: in the
    KB a neuron can be registered to templates it has no file for (male-CNS
    neurons are registered to both the brain and the VNC template).

      no neurons, or none imaged                -> not_started
      >= min_fraction imaged and samples served -> done
      otherwise                                 -> in_progress
    """
    store = cfg.get("store", "kb")
    sf = _store_site(connectome, store)
    n, img = _cypher(ctx, store, _IMAGES_Q, {"sf": sf})[0]
    where = store.upper()
    if not n:
        return "not_started", "no neurons for Site %s in %s" % (sf, where)
    if not img:
        return "not_started", "none of %d neurons has a skeleton or mesh in %s" % (n, where)
    detail = "%d of %d neurons imaged in %s (%s)" % (img, n, where, _pct(img, n))
    k = int(cfg.get("sample", 10))
    missing = []
    sampled = 0
    for short_form, files in _cypher(ctx, store, _IMAGE_SAMPLE_Q, {"sf": sf, "k": k}):
        urls = [u for u in (_first_url(obj) or _first_url(swc) for obj, swc in files) if u]
        if not urls:
            continue
        sampled += 1
        if not any(_url_exists(u) for u in urls):
            missing.append(urls[0])
    if missing:
        return "in_progress", ("%s; %d of %d sampled neurons have no file on the data server, "
                               "e.g. %s" % (detail, len(missing), sampled, missing[0]))
    if img / n < float(cfg.get("min_fraction", 0.99)):
        return "in_progress", detail
    return "done", "%s; files served for %d sampled neurons" % (detail, sampled)


_ROI_Q = ("MATCH (:DataSet {short_form:$ds})<-[:has_source]-(i:Individual) "
          "WHERE NOT i:Deprecated "
          "OPTIONAL MATCH (i)<-[:depicts]-()-[r:in_register_with]->() "
          "WITH i, max(CASE WHEN r IS NULL THEN 0 ELSE 1 END) AS img "
          "RETURN count(i), sum(img)")


def _roi_counts(cfg, ctx, connectome):
    ds = cfg.get("dataset") or connectome.get("roi_dataset")
    if not ds:
        raise NotConfigured("no roi_dataset in manifest")
    store = cfg.get("store", "kb")
    n, img = _cypher(ctx, store, _ROI_Q, {"ds": ds})[0]
    return ds, store.upper(), n or 0, img or 0


def probe_rois(cfg, ctx, connectome, stage_id=None):
    """ROIs loaded: individuals in the connectome's ROI DataSet (e.g. Berg2025aroi)."""
    ds, where, n, img = _roi_counts(cfg, ctx, connectome)
    if not n:
        return "not_started", "no ROI individuals in DataSet %s in %s" % (ds, where)
    return "done", "%d ROIs in %s (%s), %d with images" % (n, ds, where, img)


# Generic classes every neuron gets before typing.
_GENERIC_NEURON_CLASSES = ["FBbt_00005106", "FBbt_00047095", "FBbt_00001446"]
_TYPING_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
             "WHERE NOT n:Deprecated "
             "OPTIONAL MATCH (n)-[:INSTANCEOF]->(c:Class) WHERE NOT c.short_form IN $generic "
             "WITH n, count(c) AS k "
             "RETURN count(n), sum(CASE WHEN k > 0 THEN 1 ELSE 0 END)")


def probe_typing(cfg, ctx, connectome, stage_id=None):
    """FBbt annotations: share of the Site's neurons typed beyond neuron /
    adult neuron / larval neuron (the connectome-curation records)."""
    store = cfg.get("store", "kb")
    sf = _store_site(connectome, store)
    n, typed = _cypher(ctx, store, _TYPING_Q,
                       {"sf": sf, "generic": cfg.get("generic", _GENERIC_NEURON_CLASSES)})[0]
    where = store.upper()
    if not n:
        return "not_started", "no neurons for Site %s in %s" % (sf, where)
    detail = "%d of %d neurons have an FBbt type in %s (%s)" % (typed, n, where, _pct(typed, n))
    if not typed:
        return "not_started", detail
    if typed / n < float(cfg.get("min_fraction", 0.9)):
        return "in_progress", detail
    return "done", detail


_NBLAST_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
             "WHERE NOT n:Deprecated "
             "OPTIONAL MATCH (n)<-[:depicts]-()-[r:in_register_with]->() WHERE r.swc IS NOT NULL "
             "WITH n, count(r) AS k WHERE k > 0 "
             "RETURN count(n), "
             "sum(CASE WHEN (n)-[:has_similar_morphology_to]-() THEN 1 ELSE 0 END)")


def probe_nblast(cfg, ctx, connectome, stage_id=None):
    """NBLAST: share of the Site's skeletonised neurons (a registered swc) with at
    least one has_similar_morphology_to edge.

    Defaults to PDB: the scores come from VFB_similarity_import's Jenkins TSVs and
    are added to PDB by the release's polishing step, never curated in the KB. Says
    whether each neuron has been scored, not whether its score is from its current
    skeleton.
    """
    store = cfg.get("store", "pdb")
    sf = _store_site(connectome, store)
    # The fill and live probes ask the same question of PDB: ask it once.
    key = ("_nblast", store, sf)
    if key not in ctx:
        ctx[key] = _cypher(ctx, store, _NBLAST_Q, {"sf": sf})[0]
    n, scored = ctx[key]
    where = store.upper()
    if not n:
        return "not_started", "no neurons with a skeleton for Site %s in %s" % (sf, where)
    detail = "%d of %d skeletonised neurons have NBLAST scores in %s (%s)" % (
        scored or 0, n, where, _pct(scored or 0, n))
    if not scored:
        return "not_started", detail
    if scored / n < float(cfg.get("min_fraction", 0.99)):
        return "in_progress", detail
    return "done", detail


_NT_Q = ("MATCH (:Site {short_form:$sf})<-[:database_cross_reference]-(n:Individual) "
         "WHERE NOT n:Deprecated "
         "OPTIONAL MATCH (n)-[r:capable_of]->(:Class) WHERE r.confidence_value IS NOT NULL "
         "WITH n, count(r) AS k "
         "RETURN count(n), sum(CASE WHEN k > 0 THEN 1 ELSE 0 END)")


def probe_nt_predictions(cfg, ctx, connectome, stage_id=None):
    """NT predictions: share of the Site's neurons with a predicted neurotransmitter
    (a capable_of edge to a GO NT-secretion class carrying a confidence_value).

    Defaults to PDB: the predictions are built as VFB_NT.owl in
    vfb-neurotransmitter-predictions and loaded by the release, never curated in
    the KB. Done when any neuron on the current Site has one, since neurons under
    the presynapse cutoff (and BANC's conflicts with verified NTs) are excluded by
    design; the tooltip gives the share. Predictions still on an older Site leave
    the current Site's cell not started.
    """
    store = cfg.get("store", "pdb")
    sf = _store_site(connectome, store)
    key = ("_nt", store, sf)
    if key not in ctx:
        ctx[key] = _cypher(ctx, store, _NT_Q, {"sf": sf})[0]
    n, predicted = ctx[key]
    where = store.upper()
    if not n:
        return "not_started", "no neurons for Site %s in %s" % (sf, where)
    detail = "%d of %d neurons have NT predictions in %s (%s)" % (
        predicted or 0, n, where, _pct(predicted or 0, n))
    if not predicted:
        return "not_started", detail
    if predicted / n < float(cfg.get("min_fraction", 0)):
        return "in_progress", detail
    return "done", detail


_EARLIER_SITES_Q = ("MATCH (old:Site)-[:term_replaced_by*1..8]->(:Site {short_form:$sf}) "
                    "RETURN DISTINCT old.short_form")


def _earlier_sites(ctx, connectome):
    """Short_forms of every Site the current one replaced, from both stores."""
    key = ("_earlier", connectome.get("vfb_site"), connectome.get("kb_site"))
    if key not in ctx:
        found = set()
        for store in ("kb", "pdb"):
            try:
                rows = _cypher(ctx, store, _EARLIER_SITES_Q,
                               {"sf": _store_site(connectome, store)})
            except Exception:             # noqa: BLE001
                continue
            found.update(r[0] for r in rows if r and r[0])
        ctx[key] = found
    return ctx[key]


_NT_REPO = "VirtualFlyBrain/vfb-neurotransmitter-predictions"
_NT_MAKEFILE = "src/ontology/VFB_NT.Makefile"


def probe_nt_release(cfg, ctx, connectome, stage_id=None):
    """NT predictions: which Site the published predictions were built from.

    The release loads VFB_NT.owl.gz from the latest GitHub release of
    vfb-neurotransmitter-predictions (vfb-k8s nt-publish). The OWL does not say
    which connectome versions it used; VFB_NT.Makefile names the Site
    short_form for each dataset, so this reads it at that release's tag:

      current Site named                 -> done
      only an earlier Site named         -> needs_update
      no Site of this connectome named   -> not_started
    """
    repo = cfg.get("repo", _NT_REPO)
    try:
        rel = ctx.get(("_nt_release", repo))
        if rel is None:
            gh_token = os.environ.get("GITHUB_TOKEN")
            rel = json.loads(_get(
                "https://api.github.com/repos/%s/releases/latest" % repo,
                headers={"Authorization": "Bearer " + gh_token} if gh_token else None))
            ctx[("_nt_release", repo)] = rel
        tag = rel["tag_name"]
        mk_key = ("_nt_makefile", repo, tag)
        if mk_key not in ctx:
            ctx[mk_key] = _get("https://raw.githubusercontent.com/%s/%s/%s" % (
                repo, urllib.parse.quote(tag), cfg.get("makefile", _NT_MAKEFILE)))
        text = ctx[mk_key]
    except Exception as e:                # noqa: BLE001
        return "unknown", "%s release unreachable: %s" % (repo, e)
    named = {_norm_site(t) for t in re.findall(r"'([^'\s]+)'", text)}
    current = connectome.get("kb_site") or connectome.get("vfb_site")
    where = "release %s of %s" % (tag, repo)
    if _norm_site(current) in named or _norm_site(connectome.get("vfb_site")) in named:
        return "done", "%s built from Site %s" % (where, current)
    older = sorted(sf for sf in _earlier_sites(ctx, connectome) if _norm_site(sf) in named)
    if older:
        return "needs_update", "%s built from earlier Site %s, not %s" % (
            where, ", ".join(older), current)
    return "not_started", "%s names no Site of this connectome" % where


def probe_not_applicable(cfg, ctx, connectome, stage_id=None):
    """A stage that will not be done for this connectome (cfg `reason`)."""
    return "not_applicable", cfg.get("reason") or "not applicable"


_RETIRED_Q = ("MATCH (t:Site {short_form:$sf}) "
              "MATCH (old:Site)-[:term_replaced_by*1..8]->(t) "
              "OPTIONAL MATCH (old)<-[:database_cross_reference]-(n:Individual) "
              "WHERE NOT (n)-[:database_cross_reference]->(t) AND NOT n:DataSet "
              "RETURN old.short_form, 'Deprecated' IN labels(old), count(n), "
              "sum(CASE WHEN n:Deprecated THEN 1 ELSE 0 END), old.link_base")

_NEUPRINT_DS_RE = re.compile(r"neuprint\.janelia\.org/.*?[?&]dataset=([^&]+)")


def _neuprint_link_dataset(link_base):
    """'manc:v1.0' from a neuPrint Site's link_base, else None."""
    link = link_base[0] if isinstance(link_base, list) and link_base else link_base
    m = _NEUPRINT_DS_RE.search(link or "")
    return urllib.parse.unquote(m.group(1)) if m else None


def _neuprint_datasets(ctx):
    """Datasets neuPrint serves now (cached per run), or None if unknown."""
    if "_neuprint_datasets" not in ctx:
        token = os.environ.get("NEUPRINT_TOKEN")
        found = None
        if token:
            try:
                found = set(json.loads(_get(
                    "https://neuprint.janelia.org/api/dbmeta/datasets",
                    headers={"Authorization": "Bearer " + token})) or {})
            except Exception:             # noqa: BLE001
                found = None
        ctx["_neuprint_datasets"] = found
    return ctx["_neuprint_datasets"]


def probe_retired(cfg, ctx, connectome, stage_id=None):
    """Old version retired, per VFB's deprecation policy (VFB2 docs, Data > EM >
    Versions & Deprecation): every neuron on an earlier Site (term_replaced_by ->
    current) but not on the current one is deprecated, and each earlier Site is
    deprecated only if its links no longer resolve.

      no earlier Site                                   -> done ("nothing to retire")
      dropped neurons all deprecated, Sites consistent  -> done
      a dropped neuron not deprecated, or a Site
        deprecated while upstream still serves it (or
        the reverse)                                    -> in_progress

    Whether an old Site's upstream still serves it is only checked for neuPrint
    (needs NEUPRINT_TOKEN); other Sites are left as they are.
    """
    store = cfg.get("store", "kb")
    sf = _store_site(connectome, store)
    rows = _cypher(ctx, store, _RETIRED_Q, {"sf": sf})
    if not rows:
        return "done", "no earlier release of Site %s in %s, nothing to retire" % (
            sf, store.upper())
    parts, outstanding = [], 0
    for row in rows:
        old, old_dep, dropped, dep = row[:4]
        link_base = row[4] if len(row) > 4 else None
        left = dropped - dep
        outstanding += left
        part = "%s: %d of %d dropped neurons deprecated" % (old, dep, dropped)
        np_ds = _neuprint_link_dataset(link_base)
        served = _neuprint_datasets(ctx) if np_ds else None
        if served is not None:
            if old_dep and np_ds in served:
                outstanding += 1
                part += ", Site deprecated but neuPrint still serves %s" % np_ds
            elif not old_dep and np_ds not in served:
                outstanding += 1
                part += ", Site not deprecated but neuPrint no longer serves %s" % np_ds
        parts.append(part)
    detail = "; ".join(parts) + " (%s)" % store.upper()
    return ("in_progress" if outstanding else "done"), detail


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #
_FILL = {
    "owl_index": probe_owl_index,
    "owl_header": probe_owl_file,      # old name, kept for manifests that use it
    "owl_file": probe_owl_file,
    "repo_glob": probe_repo_glob,
    "jenkins": probe_jenkins,
    "manual": probe_manual,
    "pdb_cypher": probe_pdb_exists,
    "pdb_dataset": probe_pdb_dataset,
    "kb_dataset": probe_kb_dataset,
    "kb_cypher": probe_kb_exists,
    "images": probe_images,
    "rois": probe_rois,
    "typing": probe_typing,
    "retired": probe_retired,
    "nblast": probe_nblast,
    "nt_predictions": probe_nt_predictions,
    "nt_release": probe_nt_release,
    "not_applicable": probe_not_applicable,
}

# Fill probes that can also be a cell's live probe, run against PDB.
_STORE_PROBES = ("images", "rois", "typing", "retired", "nblast", "nt_predictions")


def _run_fill_once(cfg, ctx, connectome, stage_id):
    if not cfg:
        # "unknown", NOT "not_started": an unwired cell means we never checked,
        # which is not the same claim as "this work has not begun".
        return "unknown", "no probe configured for this cell"
    fn = _FILL.get(cfg.get("type"))
    if not fn:
        return "unknown", "unknown probe type: %s" % cfg.get("type")
    try:
        state, detail = fn(cfg, ctx, connectome, stage_id)
    except NotConfigured as e:
        return "unknown", str(e)
    except StoreUnavailable as e:
        if cfg.get("type") in _STORE_PROBES and cfg.get("store", "kb") == "kb":
            # Better a PDB answer (a release behind) than none; the note keeps
            # the run marked as having a broken check.
            state, detail = _run_fill_once(dict(cfg, store="pdb"), ctx, connectome, stage_id)
            return state, "%s; showing PDB instead: %s" % (_scrub(str(e)), detail)
        return "unknown", _scrub(str(e))
    except Exception as e:                # noqa: BLE001
        return "unknown", _scrub("probe error: %s" % e)
    return state, _scrub(detail)


# Fill probes that look only at the current Site's neurons. Work done for the
# Site it replaced doesn't show in them, so a not-started or partial result is
# also checked against that previous Site (see run_fill).
_CARRY_OVER = ("images", "typing", "nblast", "nt_predictions", "kb_cypher",
               "pdb_cypher")
_PREV_SITE_Q = ("MATCH (old:Site)-[:term_replaced_by]->(:Site {short_form:$sf}) "
                "RETURN old.short_form")


def _previous_site(ctx, connectome):
    """The connectome with its Sites set to the ones its current Site replaced
    (one term_replaced_by step back), or None if there is none.

    Asks both stores: a new Site is usually in the KB before PDB, and the KB
    and PDB spell short_forms differently.
    """
    key = ("_prev", connectome.get("vfb_site"), connectome.get("kb_site"))
    if key not in ctx:
        prev = {}
        for store in ("kb", "pdb"):
            try:
                rows = _cypher(ctx, store, _PREV_SITE_Q,
                               {"sf": _store_site(connectome, store)})
            except Exception:             # noqa: BLE001
                continue
            if len(rows) == 1:
                prev[store] = rows[0][0]
        ctx[key] = prev
    prev = ctx[key]
    if not prev:
        return None
    old = dict(connectome)
    old["kb_site"] = prev.get("kb") or prev["pdb"]
    pdb_sf = prev.get("pdb")
    if not pdb_sf:
        try:
            pdb_sf = _pdb_spelling(ctx, prev["kb"])
        except Exception:                 # noqa: BLE001
            pdb_sf = None
    old["vfb_site"] = pdb_sf or prev["kb"]
    return old


def run_fill(cfg, ctx, connectome, stage_id, carry_over=True):
    """Run a cell's fill probe. For the per-Site probes (_CARRY_OVER), a result
    short of done is checked against the previous Site too: if the work was done
    there, the cell is needs_update (done for the old Site, not yet the new)."""
    state, detail = _run_fill_once(cfg, ctx, connectome, stage_id)
    if (not carry_over or state not in ("not_started", "in_progress")
            or not cfg or cfg.get("type") not in _CARRY_OVER or cfg.get("query")):
        return state, detail
    old = _previous_site(ctx, connectome)
    if not old:
        return state, detail
    old_state, old_detail = _run_fill_once(cfg, ctx, old, stage_id)
    if old_state != "done":
        return state, detail
    return "needs_update", _scrub("done for previous Site %s, not yet for %s: %s; "
                                  "previous Site: %s" % (
                                      old["kb_site"], connectome.get("kb_site")
                                      or connectome.get("vfb_site"), detail, old_detail))


_UPDATE = {
    "neuprint_upstream": probe_neuprint_upstream,
    "gcs_versions": probe_gcs_versions,
    "codex_version": probe_codex_version,
}


def run_update(cfg, ctx, connectome, stage_id=None):
    if not cfg:
        return None, ""
    fn = _UPDATE.get(cfg.get("type"))
    if not fn:
        return None, ""
    # Several cells of a row can ask the same upstream question: ask it once.
    key = ("_update", json.dumps(cfg, sort_keys=True), connectome.get("label"),
           _built_version(connectome))
    if key not in ctx:
        try:
            ctx[key] = fn(cfg, ctx, connectome)
        except Exception as e:                # noqa: BLE001
            ctx[key] = (None, "update probe error: %s" % e)
    needs, detail = ctx[key]
    if needs and stage_id == "dataset":
        detail += "; no Site for it in the KB yet"
    return needs, _scrub(detail)


def run_live(cfg, ctx, connectome, stage_id):
    if cfg and cfg.get("type") in _STORE_PROBES:
        state, detail = run_fill(dict(cfg, store="pdb"), ctx, connectome, stage_id,
                                 carry_over=False)
        live = {"done": True, "unknown": None}.get(state, False)
        return live, "live: " + detail
    if not cfg or cfg.get("type") != "pdb_cypher":
        return None, ""
    try:
        live, detail = probe_pdb_cypher(cfg, ctx, connectome, stage_id)
    except Exception as e:                # noqa: BLE001
        return None, _scrub("live probe error: %s" % e)
    return live, _scrub(detail)
