"""Offline tests for the dashboard probes (no network, no credentials)."""
import importlib.util
import os

HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location(
    "dashboard_probes", os.path.join(HERE, "..", "dashboard", "probes.py"))
probes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probes)


def test_short_secret_is_not_replaced_in_published_text(monkeypatch):
    # Replacing a short secret that also occurs in ordinary text reveals it.
    monkeypatch.setenv("KB_PASSWORD", "vfb")
    monkeypatch.delenv("KB_USER", raising=False)
    text = "in repo: src/vfb_connectomics_import/x.tsv"
    assert probes._scrub(text) == text


def test_long_secret_and_basic_token_are_replaced(monkeypatch):
    monkeypatch.setenv("KB_USER", "reader")
    monkeypatch.setenv("KB_PASSWORD", "a-long-enough-password")
    token = probes.kb_auth_header()["Authorization"].split()[1]
    out = probes._scrub("pw a-long-enough-password hdr %s" % token)
    assert "a-long-enough-password" not in out and token not in out


OFN = ("Ontology(<http://virtualflybrain.org/data/VFB/OWL/connectome_manc.owl>\n"
       "<http://virtualflybrain.org/data/VFB/OWL/neuprint_JRC_Manc_1_2_1_import.owl>\n"
       'Annotation(<http://purl.org/dc/terms/source> "manc:v1.2.1 (Site neuprint_JRC_Manc_1_2_1)")\n')
RDF = ('<owl:Ontology rdf:about="http://virtualflybrain.org/data/VFB/OWL/region_connectivity_manc.owl">\n'
       "<dcterms:source>manc:v1.2.1</dcterms:source>\n<owl:versionInfo>v1.2.1</owl:versionInfo>\n")
MANC_121 = {"vfb_site": "neuprint_JRC_Manc_1_2_1", "version": "1.2.1"}
MANC_123 = {"kb_site": "neuprint_JRC_Manc_1_2_3", "vfb_site": "neuprint_JRC_Manc_1_2_3",
            "version": "1.2.3"}


def test_judge_ofn_header_by_site():
    assert probes.judge_owl_head(OFN, MANC_121)[0] == "done"
    state, detail = probes.judge_owl_head(OFN, MANC_123)
    assert state == "needs_update" and "neuprint_JRC_Manc_1_2_3" in detail


def test_judge_rdf_header_by_version_info():
    assert probes.judge_owl_head(RDF, MANC_121)[0] == "done"
    assert probes.judge_owl_head(RDF, MANC_123)[0] == "needs_update"
    assert probes.judge_owl_head(RDF, {"vfb_site": "x"})[0] == "unknown"


def test_judge_unstamped_header():
    assert probes.judge_owl_head("Ontology(<http://x/y.owl>\n", MANC_121) == (
        "needs_update", "release not recorded in the file")


def test_gzip_head_decodes_a_truncated_stream():
    import gzip
    data = gzip.compress((RDF + "x" * 200000).encode())
    assert probes._gunzip_head(data[:2000]).decode().startswith("<owl:Ontology")


def test_repo_file_head(tmp_path):
    import gzip
    (tmp_path / "c.owl.gz").write_bytes(gzip.compress(OFN.encode()))
    ctx = {"repo_root": str(tmp_path)}
    state, detail = probes.probe_owl_file({"path": "c.owl.gz"}, ctx, MANC_123)
    assert state == "needs_update" and detail.startswith("repo: c.owl.gz")
    assert probes.probe_owl_file({"path": "none.owl.gz"}, ctx, MANC_123)[0] == "not_started"


def test_version_from_site_label():
    assert probes.version_from_label("Neuprint web interface - MANC:v1.2.3") == "1.2.3"
    assert probes.version_from_label("BANC web interface v888") == "888"
    assert probes.version_from_label("VFB CATMAID L1 CNS") is None


def _fake_cypher(monkeypatch, answers):
    """answers: list of row-lists returned by successive _cypher calls."""
    calls = iter(answers)
    monkeypatch.setattr(probes, "_cypher", lambda *a, **k: next(calls))


def test_images_states(monkeypatch):
    c = {"vfb_site": "S"}
    monkeypatch.setattr(probes, "_url_exists", lambda url: True)
    _fake_cypher(monkeypatch, [[[100, 0]]])
    assert probes.probe_images({}, {}, c)[0] == "not_started"
    _fake_cypher(monkeypatch, [[[100, 100]], [["n1", [[["http://x/volume_man.obj"], None]]]]])
    assert probes.probe_images({"sample": 1}, {}, c)[0] == "done"
    _fake_cypher(monkeypatch, [[[100, 50]], []])
    assert probes.probe_images({}, {}, c)[0] == "in_progress"
    monkeypatch.setattr(probes, "_url_exists", lambda url: False)
    _fake_cypher(monkeypatch, [[[100, 100]], [["n1", [[None, ["http://x/volume.swc"]]]]]])
    state, detail = probes.probe_images({"sample": 1}, {}, c)
    assert state == "in_progress" and "no file on the data server" in detail
    # A neuron registered to two templates passes if either file is served
    monkeypatch.setattr(probes, "_url_exists", lambda url: "/VNC/" in url)
    _fake_cypher(monkeypatch, [[[100, 100]], [["n1", [[["http://x/BRAIN/volume_man.obj"], None],
                                                      [["http://x/VNC/volume_man.obj"], None]]]]])
    assert probes.probe_images({"sample": 1}, {}, c)[0] == "done"


def test_typing_and_rois(monkeypatch):
    c = {"vfb_site": "S", "roi_dataset": "Xroi"}
    _fake_cypher(monkeypatch, [[[100, 95]]])
    assert probes.probe_typing({}, {}, c)[0] == "done"
    _fake_cypher(monkeypatch, [[[100, 60]]])
    assert probes.probe_typing({}, {}, c)[0] == "in_progress"
    _fake_cypher(monkeypatch, [[[10, 10]]])
    assert probes.probe_rois({}, {}, c)[0] == "done"
    _fake_cypher(monkeypatch, [[[0, 0]]])
    assert probes.probe_rois({}, {}, c)[0] == "not_started"
    assert probes.run_fill({"type": "rois"}, {}, {"vfb_site": "S"}, "rois") == (
        "unknown", "no roi_dataset in manifest")


def test_nblast(monkeypatch):
    c = {"vfb_site": "S"}
    _fake_cypher(monkeypatch, [[[1000, 999]]])
    state, detail = probes.probe_nblast({}, {}, c)
    assert state == "done" and "in PDB" in detail
    _fake_cypher(monkeypatch, [[[1000, 500]]])
    assert probes.probe_nblast({}, {}, c)[0] == "in_progress"
    _fake_cypher(monkeypatch, [[[1000, None]]])
    assert probes.probe_nblast({}, {}, c)[0] == "not_started"
    _fake_cypher(monkeypatch, [[[0, None]]])
    assert probes.probe_nblast({}, {}, c)[0] == "not_started"


def test_nblast_fill_and_live_share_one_query(monkeypatch):
    calls = []

    def fake(ctx, store, q, params=None):
        calls.append(store)
        return [[10, 10]]
    monkeypatch.setattr(probes, "_cypher", fake)
    ctx, c = {}, {"vfb_site": "S"}
    assert probes.run_fill({"type": "nblast"}, ctx, c, "nblast")[0] == "done"
    assert probes.run_live({"type": "nblast"}, ctx, c, "nblast")[0] is True
    assert calls == ["pdb"]


def test_retired(monkeypatch):
    c = {"vfb_site": "S2"}
    _fake_cypher(monkeypatch, [[]])
    assert probes.probe_retired({}, {}, c)[0] == "done"
    # An old Site left undeprecated is fine (its links may still resolve).
    _fake_cypher(monkeypatch, [[["S1", False, 10, 10, None]]])
    assert probes.probe_retired({}, {}, c)[0] == "done"
    _fake_cypher(monkeypatch, [[["S1", True, 10, 9, None]]])
    state, detail = probes.probe_retired({}, {}, c)
    assert state == "in_progress" and "9 of 10" in detail


NP_LINK = ["https://neuprint.janelia.org/results?dataset=manc:v1.0&qt=findneurons&q=1"]
NP_LINK_ENC = ["https://neuprint.janelia.org/results?dataset=male-cns%3Av0.9&qt=findneurons"]


def test_neuprint_link_dataset():
    assert probes._neuprint_link_dataset(NP_LINK) == "manc:v1.0"
    assert probes._neuprint_link_dataset(NP_LINK_ENC) == "male-cns:v0.9"
    assert probes._neuprint_link_dataset(
        ["https://codex.flywire.ai/app/cell_details?dataset=banc&root_id="]) is None


def test_retired_site_deprecation_follows_upstream(monkeypatch):
    c = {"vfb_site": "S2"}
    ctx = {"_neuprint_datasets": {"manc:v1.0", "manc:v1.2.3"}}
    # deprecated while neuPrint still serves it -> wrong
    _fake_cypher(monkeypatch, [[["S1", True, 5, 5, NP_LINK]]])
    state, detail = probes.probe_retired({}, dict(ctx), c)
    assert state == "in_progress" and "still serves manc:v1.0" in detail
    # live upstream and not deprecated -> fine
    _fake_cypher(monkeypatch, [[["S1", False, 5, 5, NP_LINK]]])
    assert probes.probe_retired({}, dict(ctx), c)[0] == "done"
    # gone upstream but not deprecated -> wrong
    _fake_cypher(monkeypatch, [[["S1", False, 5, 5, NP_LINK_ENC]]])
    state, detail = probes.probe_retired({}, dict(ctx), c)
    assert state == "in_progress" and "no longer serves male-cns:v0.9" in detail
    # upstream unknown (no token) -> not judged
    _fake_cypher(monkeypatch, [[["S1", True, 5, 5, NP_LINK]]])
    assert probes.probe_retired({}, {"_neuprint_datasets": None}, c)[0] == "done"


def test_store_probe_as_live_probe_runs_against_pdb(monkeypatch):
    seen = []

    def fake(ctx, store, q, params=None):
        seen.append(store)
        return [[10, 10]]
    monkeypatch.setattr(probes, "_cypher", fake)
    live, detail = probes.run_live({"type": "typing"}, {}, {"vfb_site": "S"}, "types")
    assert live is True and seen == ["pdb"] and detail.startswith("live: ")


def test_failed_checks_picks_out_broken_probes_only():
    import sys
    sys.path.insert(0, os.path.join(HERE, "..", "dashboard"))
    import generate
    rows = [{"c": {"id": "x", "label": "X"}, "target_note": "current Site S (from KB)",
             "cells": {"a": {"detail": "PDB unreachable: timed out"},
                       "b": {"detail": "no probe configured for this cell"},
                       "c": {"detail": "no roi_dataset in manifest"}}}]
    assert generate.failed_checks(rows, ["a", "b", "c"]) == ["X / a: PDB unreachable: timed out"]


def test_site_not_created_yet_is_not_a_failed_check(monkeypatch):
    # A new dataset (e.g. FANC before its load) has no Site anywhere yet.
    import sys
    sys.path.insert(0, os.path.join(HERE, "..", "dashboard"))
    import generate
    monkeypatch.setattr(probes, "_cypher", lambda ctx, store, q, p: [])
    c, note = probes.resolve_target({}, {"vfb_site": "FANC_v1816"})
    assert c["vfb_site"] == "FANC_v1816"
    assert note == "Site FANC_v1816 not in KB or PDB yet; using the manifest"
    rows = [{"c": {"id": "x", "label": "X"}, "target_note": note, "cells": {}}]
    assert generate.failed_checks(rows, []) == []


def test_unreachable_stores_are_a_failed_check(monkeypatch):
    def down(ctx, store, q, p):
        raise probes.StoreUnavailable(store)
    monkeypatch.setattr(probes, "_cypher", down)
    _c, note = probes.resolve_target({}, {"vfb_site": "S"})
    assert "no store reachable" in note


def test_nt_predictions(monkeypatch):
    c = {"vfb_site": "S"}
    _fake_cypher(monkeypatch, [[[1000, 400]]])
    state, detail = probes.probe_nt_predictions({}, {}, c)
    assert state == "done" and "400 of 1000" in detail
    _fake_cypher(monkeypatch, [[[1000, 400]]])
    assert probes.probe_nt_predictions({"min_fraction": 0.5}, {}, c)[0] == "in_progress"
    _fake_cypher(monkeypatch, [[[1000, 0]]])
    assert probes.probe_nt_predictions({}, {}, c)[0] == "not_started"
    _fake_cypher(monkeypatch, [[[0, None]]])
    assert probes.probe_nt_predictions({}, {}, c)[0] == "not_started"


def _fake_post(monkeypatch, site_row, ds_rows, total, named_count=None):
    """Stub _post_json with the dataset-record probe's statements, in order."""
    def res(rows):
        return {"data": [{"row": r} for r in rows]}

    results = [res([site_row] if site_row else []), res(ds_rows), res([[total]])]
    if named_count is not None:
        results.append(res([[named_count]]))
    monkeypatch.setattr(probes, "_post_json",
                        lambda *a, **k: {"results": results, "errors": []})


def _ds(cfg=None, c=None):
    c = c or {"vfb_site": "S"}
    return probes.probe_pdb_dataset(cfg or {}, {"pdb_tx_url": "u"}, c)


def test_dataset_record_one_dataset_covers_all(monkeypatch):
    _fake_post(monkeypatch, [True, [True]], [["D1", 10], ["D0", 4]], 10)
    state, detail = _ds()
    assert state == "done" and "D1 is the source of all 10" in detail
    assert "D0 on 4" in detail


def test_dataset_record_problems(monkeypatch):
    _fake_post(monkeypatch, None, [], 0)
    assert _ds()[0] == "not_started"
    _fake_post(monkeypatch, [True, None], [["D1", 10]], 10)
    assert "is_data_source unset" in _ds()[1]
    # Split across DataSets with no overlap: none covers every neuron.
    _fake_post(monkeypatch, [True, True], [["D1", 6], ["D2", 4]], 10)
    state, detail = _ds()
    assert state == "in_progress" and "no DataSet is the source" in detail
    _fake_post(monkeypatch, [True, True], [["D1", 9], [None, 1]], 10)
    assert "1 neurons have no DataSet" in _ds()[1]
    # The manifest's DataSet must be the covering one.
    _fake_post(monkeypatch, [True, True], [["D1", 10]], 10, named_count=1)
    state, detail = _ds(c={"vfb_site": "S", "vfb_dataset": "D2"})
    assert state == "in_progress" and "'D2' is the source of 0" in detail


def test_dataset_record_no_neurons_yet(monkeypatch):
    _fake_post(monkeypatch, [True, True], [], 0, named_count=1)
    state, detail = _ds(c={"vfb_site": "S", "vfb_dataset": "D"})
    assert state == "done" and "no neurons yet" in detail
    _fake_post(monkeypatch, [True, True], [], 0, named_count=0)
    assert _ds(c={"vfb_site": "S", "vfb_dataset": "D"})[0] == "in_progress"


def test_dataset_record_several_datasets(monkeypatch):
    _fake_post(monkeypatch, [True, True], [["D1", 6], ["D2", 4]], 10)
    state, detail = _ds({"single_dataset": False})
    assert state == "done" and "10 neurons across 2 DataSets" in detail


def test_update_asked_once_and_dataset_note(monkeypatch):
    calls = []

    def fake(cfg, ctx, c):
        calls.append(1)
        return True, "upstream v2 available (current Site v1)"
    monkeypatch.setitem(probes._UPDATE, "fake", fake)
    ctx, c = {}, {"label": "X", "version": "1"}
    needs, detail = probes.run_update({"type": "fake"}, ctx, c, "dataset")
    assert needs and detail.endswith("no Site for it in the KB yet")
    needs, detail = probes.run_update({"type": "fake"}, ctx, c, "n2n")
    assert needs and "no Site" not in detail
    assert calls == [1]


def _carry_over_cypher(monkeypatch, scored, prev=("Old",)):
    """NT probe answers by Site; the previous-Site query returns `prev`."""
    def fake(ctx, store, q, params=None):
        if q == probes._PREV_SITE_Q:
            return [[p] for p in prev] if params["sf"] == "New" else []
        return [scored[params["sf"]]]
    monkeypatch.setattr(probes, "_cypher", fake)
    monkeypatch.setattr(probes, "_pdb_spelling", lambda ctx, sf: sf)


def test_done_for_previous_site_is_needs_update(monkeypatch):
    _carry_over_cypher(monkeypatch, {"New": [10, 0], "Old": [10, 5]})
    state, detail = probes.run_fill({"type": "nt_predictions"}, {}, {"vfb_site": "New"}, "nt")
    assert state == "needs_update" and "done for previous Site Old" in detail


def test_previous_site_not_done_keeps_state(monkeypatch):
    _carry_over_cypher(monkeypatch, {"New": [10, 0], "Old": [10, 0]})
    assert probes.run_fill({"type": "nt_predictions"}, {}, {"vfb_site": "New"}, "nt")[0] == "not_started"
    # No previous Site: unchanged.
    _carry_over_cypher(monkeypatch, {"New": [10, 0]}, prev=())
    assert probes.run_fill({"type": "nt_predictions"}, {}, {"vfb_site": "New"}, "nt")[0] == "not_started"


def test_live_probe_does_not_carry_over(monkeypatch):
    _carry_over_cypher(monkeypatch, {"New": [10, 0], "Old": [10, 5]})
    live, _ = probes.run_live({"type": "nt_predictions"}, {}, {"vfb_site": "New"}, "nt")
    assert live is False


_MAKEFILE = ("my-venv/bin/python3 make_neuprint_template.py $(CUTOFF) $(TOKEN) "
             "'male-cns:v1.0' 'male-cns_v1_0' &&\\\n"
             "my-venv/bin/python3 make_template_from_file.py $(CUTOFF) 'BANC626' "
             "'data/banc_predictions.tsv'\n")


def _fake_nt_release(monkeypatch, earlier=()):
    def get(url, headers=None):
        if url.endswith("/releases/latest"):
            return '{"tag_name": "v1"}'
        assert "/v1/src/ontology/VFB_NT.Makefile" in url
        return _MAKEFILE
    monkeypatch.setattr(probes, "_get", get)
    monkeypatch.setattr(probes, "_cypher", lambda ctx, store, q, params=None:
                        [[e] for e in earlier] if store == "kb" else [])


def test_nt_release(monkeypatch):
    _fake_nt_release(monkeypatch)
    # The KB spelling matches the PDB one once normalised.
    state, detail = probes.probe_nt_release(
        {}, {}, {"vfb_site": "male_cns_v1_0", "kb_site": "male-cns_v1_0"})
    assert state == "done" and "release v1" in detail
    _fake_nt_release(monkeypatch, earlier=["BANC626"])
    state, detail = probes.probe_nt_release({}, {}, {"vfb_site": "BANC888"})
    assert state == "needs_update" and "earlier Site BANC626" in detail
    _fake_nt_release(monkeypatch)
    assert probes.probe_nt_release({}, {}, {"vfb_site": "flywire783"})[0] == "not_started"


def test_nt_release_unreachable(monkeypatch):
    def get(url, headers=None):
        raise OSError("down")
    monkeypatch.setattr(probes, "_get", get)
    state, detail = probes.probe_nt_release({}, {}, {"vfb_site": "S"})
    assert state == "unknown" and "unreachable" in detail


_CODEX = ('<h2 class="dataset_tile_title">FAFB <small>v783 (CB)</small></h2>'
          '<h2 class="dataset_tile_title">BANC <small>v888 (CNS)</small></h2>')


def test_codex_version(monkeypatch):
    monkeypatch.setattr(probes, "_get", lambda url, headers=None: _CODEX)
    cfg = {"dataset": "FAFB"}
    assert probes.probe_codex_version(cfg, {}, {"version": "783"})[0] is False
    needs, detail = probes.probe_codex_version(cfg, {}, {"version": "630"})
    assert needs is True and "v783" in detail
    assert probes.probe_codex_version({"dataset": "MCNS"}, {}, {"version": "1"})[0] is None


def test_not_applicable():
    state, detail = probes.run_fill({"type": "not_applicable", "reason": "none"}, {}, {}, "nt")
    assert (state, detail) == ("not_applicable", "none")
