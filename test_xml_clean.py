"""Self-check for XML-illegal control char sanitizing. Run: python test_xml_clean.py"""
import os
import tempfile

os.environ.setdefault("RAGBASE_ROOT", os.environ.get("RAGBASE_ROOT", os.getcwd()))
os.environ.setdefault("ZAI_API_KEY", "test-key-not-used")

import networkx as nx
import rag_ingest as base


def test_clean_text():
    got = base._clean_text('likely \x0crac{x}{y} and \x08eta \x00\x1f ok')
    assert got == 'likely \\frac{x}{y} and \\beta  ok', got


def test_modal_reply_has_no_bad_chars():
    bs3 = chr(92) * 3
    reply = ('```json\n{"detailed_description": "ratio ' + bs3 + 'frac{xy}{x^2+y^2} here", '
             '"entity_info": {"entity_name": "n", "entity_type": "equation", "summary": "s"}}\n```')
    proc = object.__new__(base._mp.BaseModalProcessor)
    out = base._mp.BaseModalProcessor._robust_json_parse(proc, reply)
    assert isinstance(out, dict) and out.get("detailed_description"), out
    def walk(o):
        if isinstance(o, str):
            assert not base._XML_BAD.search(o), repr(o)
        elif isinstance(o, dict):
            [walk(v) for v in o.values()]
        elif isinstance(o, list):
            [walk(v) for v in o]
    walk(out)


def test_write_nx_graph_sanitizes():
    g = nx.Graph()
    g.add_node("a", description="x\x0crac")
    g.add_node("b")
    g.add_edge("a", "b", description="y\x08eta")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "g.graphml")
        base.NetworkXStorage_write = base._NXS.write_nx_graph
        base._NXS.write_nx_graph(g, p, "test")
        assert os.path.exists(p)


if __name__ == "__main__":
    test_clean_text()
    test_modal_reply_has_no_bad_chars()
    test_write_nx_graph_sanitizes()
    print("OK")
