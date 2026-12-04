"""Neuron-to-neuron connectivity OWL for FANC (Female Adult Nerve Cord, automated reconstruction).

    python -m vfb_connectomics_import.connectivity.cli.fanc --site FANC_v1816 \\
        --output connectome_fanc.owl

The CAVE snapshot (e.g. 1816) is taken from the Site (provenance.py, kind "cave"),
and selects the folder in the public bucket. Edges come from FANC's per-neuropil
connection counts for that snapshot
(CAVE/v<snapshot>/synapses_nov2022_human_readable_connectioncountsperneuropil.parquet,
no connection-count threshold), summed over neuropils per (pre, post) pair,
restricted to the Site's neurons, and kept where weight > --threshold. The default
threshold of 1 keeps connections of >= 2 synapses, as for every other connectome;
FANC's own *_countthresh3.parquet is the same data cut at >= 3, and the pair sums
here reproduce it exactly at that threshold (594,832 edges between annotated neurons).

The Site also cross-references FANC's glia (each depicted by its nucleus); they are
left out, since their segments are unproofread and get no connectivity in VFB. Glia
may be typed to any subclass of adult glial cell (e.g. astrocyte-like), and the KB's
Class nodes carry no FBbt hierarchy, so the subclasses are read from the PDB.
"""
from vfb_connectomics_import.connectivity.cli._common import (
    base_parser, load_pair_weights_file, write_output)
from vfb_connectomics_import.connectivity.core import ConnectomicsImport
from vfb_connect.neo.neo4j_tools import Neo4jConnect

BUCKET = "https://storage.googleapis.com/lee-lab_female-adult-nerve-cord"
PER_NEUROPIL = "synapses_nov2022_human_readable_connectioncountsperneuropil.parquet"
GLIA = "FBbt_00100497"          # adult glial cell
PDB = "http://pdb.virtualflybrain.org"


def glia_classes():
    """FBbt short_forms of adult glial cell and all its subclasses, from the PDB."""
    q = ('MATCH (c:Class)-[:SUBCLASSOF*0..]->(:Class {short_form:"%s"}) '
         'RETURN collect(DISTINCT c.short_form)' % GLIA)
    classes = Neo4jConnect(PDB, "neo4j", "vfb").commit_list([q])[0]["data"][0]["row"][0]
    if GLIA not in classes:
        raise RuntimeError(f"could not read the subclasses of {GLIA} from {PDB}")
    return classes


def neuron_accessions(ci, site, dataset=None):
    """Root ids cross-referenced to the Site, glia (of any subtype) excluded."""
    ds = ('MATCH (n)-[:has_source]->(:DataSet {short_form:"%s"}) ' % dataset) if dataset else ""
    q = (ds + 'MATCH (n:Individual)-[a:database_cross_reference|hasDbXref]->(:Site {short_form:"%s"}) '
         'WHERE NONE(t IN [(n)-[:INSTANCEOF]->(c:Class) | c.short_form] WHERE t IN %s) '
         'RETURN DISTINCT a.accession[0] AS accession' % (site, glia_classes()))
    rows = ci.vc.nc.commit_list([q])
    return [r["row"][0] for r in rows[0]["data"]] if rows else []


def main():
    parser = base_parser("Neuron-to-neuron connectivity OWL for FANC", default_site="FANC_v1816")
    parser.add_argument("--connectivity-file", type=str, default=None,
                        help="Local path or URL of the per-neuropil connection counts parquet "
                             "(default: the Site's snapshot folder in the public FANC bucket)")
    args = parser.parse_args()

    ci = ConnectomicsImport()
    prov = ci.site_provenance(args.site)
    if prov.kind != "cave" or not prov.source.startswith("fanc:"):
        parser.error(f"Site {args.site} is not a FANC snapshot ({prov.source})")
    source = args.connectivity_file or f"{BUCKET}/CAVE/v{prov.materialization}/{PER_NEUROPIL}"
    print(f"Site {args.site} -> FANC v{prov.materialization}")

    accessions = neuron_accessions(ci, args.site, args.dataset)
    if not accessions:
        parser.error(f"no neurons cross-referenced to Site {args.site}")
    print(f"{len(accessions)} neurons (glia excluded); summing per-neuropil counts from {source}")
    conn_df = load_pair_weights_file(source, accessions, "pre_root_id", "post_root_id",
                                     "num_synapses", args.threshold)
    print(f"After threshold > {args.threshold}: {len(conn_df)} edges "
          f"({int(conn_df['weight'].sum()) if len(conn_df) else 0} synapses)")
    write_output(ci, args.site, conn_df, args, prov)


if __name__ == "__main__":
    main()
